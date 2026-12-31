"""Load GitHub Actions workflows strictly, and find the secret reads in them."""

import re
from typing import Any, Iterator

import yaml

# The `secrets` context itself, not the end of a longer name such as
# `scan-secrets` and not a property of something else such as `inputs.secrets`.
CONTEXT = r"(?<![\w.-])secrets\b"
SECRET_DOT_ACCESS = re.compile(CONTEXT + r"\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
SECRET_BRACKET_ACCESS = re.compile(
    CONTEXT + r"\s*\[\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\]", re.IGNORECASE
)
# The parts of an expression that cannot reach the whole context: one secret read
# by name, whatever the spacing; a property of something else, which is how a
# space after its dot is allowed for; or a string literal, where two single quotes
# escape one. The name is part of the match, so a secret that is itself called
# SECRETS is not taken for the context. All are in one pattern so that a match
# never starts inside a literal.
HARMLESS = re.compile(
    CONTEXT + r"\s*(?:\.\s*[A-Za-z_][A-Za-z0-9_]*|\[\s*'[A-Za-z0-9_]+'\s*\])"
    r"|\.\s*[A-Za-z_][\w-]*"
    r"|'(?:[^']|'')*'",
    re.IGNORECASE,
)
SECRETS_CONTEXT = re.compile(CONTEXT, re.IGNORECASE)
# PyYAML ends a line at these; YAML 1.2 does not, so a `#` after one starts a
# comment for PyYAML only.
YAML_1_1_LINE_BREAKS = re.compile("[\x85\u2028\u2029]")

# What the YAML 1.2 core schema reads as a number: octal, hex, infinity, not-a-number,
# and then the decimal forms, which are the only ones that can print back unchanged.
YAML_1_2_NUMBER = re.compile(
    r"0o[0-7]+|0x[0-9a-fA-F]+|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"
    r"|(?P<decimal>[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?)"
)
# The other plain scalars that GitHub does not pass on as written. It reads these as
# `true`, `false` or nothing. Plain `true` and `false` come back unchanged.
YAML_1_2_RESPELLED = frozenset({"True", "TRUE", "False", "FALSE", "~", "null", "Null", "NULL"})


class WorkflowError(ValueError):
    """A workflow uses YAML that these checks refuse to interpret."""


class _WorkflowLoader(yaml.BaseLoader):
    """BaseLoader, which keeps every scalar a string, minus the YAML we refuse."""

    def compose_document(self) -> Any:
        start = self.peek_event()
        if start.version or start.tags:
            raise yaml.MarkedYAMLError(problem="YAML directive", problem_mark=start.start_mark)
        return super().compose_document()

    def compose_node(self, parent: Any, index: Any) -> Any:
        # Read from the event: a composed node no longer says if its tag was written out.
        event = self.peek_event()
        tag = getattr(event, "tag", None)
        if tag is not None:
            raise yaml.MarkedYAMLError(
                problem=f"explicit tag {tag!r}", problem_mark=event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict:
        seen = set()
        for key_node, _ in node.value:
            key = key_node.value
            if not isinstance(key_node, yaml.ScalarNode):
                problem = "mapping key that is not a scalar"
            elif "${{" in key:
                problem = f"expression in the mapping key {key!r}"
            elif key in seen:
                problem = f"duplicate mapping key {key!r}"
            else:
                seen.add(key)
                continue
            raise yaml.MarkedYAMLError(problem=problem, problem_mark=key_node.start_mark)
        return super().construct_mapping(node, deep)


def load_workflow(text: str, source: str = "workflow") -> dict[str, Any]:
    """Parse one workflow, or raise ``WorkflowError`` naming ``source`` and the reason.

    Every scalar stays a string, so ``yes``, ``on`` and ``true`` are three
    different keys, and an empty value is ``""``. PyYAML and GitHub can disagree
    on some YAML that no normal workflow needs, and a check could then miss what
    GitHub runs. So these are refused, not interpreted: duplicate mapping keys, a
    mapping key that is not a scalar or holds ``${{``, explicit tags, directives,
    more than one document, and U+0085, U+2028 or U+2029 written as such.
    """
    line_break = YAML_1_1_LINE_BREAKS.search(text)
    if line_break:
        raise WorkflowError(f"{source}: contains U+{ord(line_break.group()):04X}")
    try:
        document = yaml.load(text, Loader=_WorkflowLoader)
    except yaml.YAMLError as error:
        raise WorkflowError(f"{source}: {error}") from error
    if not isinstance(document, dict):
        raise WorkflowError(f"{source}: the top level is not a mapping")
    jobs = document.get("jobs") or {}
    if not isinstance(jobs, dict) or not all(isinstance(job, dict) for job in jobs.values()):
        raise WorkflowError(f"{source}: `jobs` is not a mapping of mappings")
    return document


def _changes_as_a_number(text: str) -> bool:
    """Whether YAML 1.2 reads this plain scalar as a number that prints as other text.

    GitHub prints a number with 15 significant digits. An exponent is refused even if it
    would come back, because its spelling differs between GitHub's parsers, and so is
    ``-0``, which not every one of them prints with its sign.
    """
    number = YAML_1_2_NUMBER.fullmatch(text)
    if not number:
        return False
    if not number["decimal"] or "e" in text.lower() or text == "-0":
        return True
    return format(float(text), ".15g") != text


def plain_values_that_change(text: str) -> list[str]:
    """Plain numbers, booleans and nulls that GitHub does not pass on as they are written.

    ``load_workflow`` gives the string ``3.10`` for both ``3.10`` and ``'3.10'``, but
    GitHub reads the first as the number 3.1. In the same way it reads plain ``True`` as
    ``true``, and plain ``~`` as nothing. Keys count too. Each is returned with its line.
    """
    return [
        f"line {event.start_mark.line + 1}: {event.value}"
        for event in yaml.parse(text, Loader=_WorkflowLoader)
        if isinstance(event, yaml.ScalarEvent)
        and event.style is None
        and (event.value in YAML_1_2_RESPELLED or _changes_as_a_number(event.value))
    ]


def strings(node: Any) -> Iterator[str]:
    """Every string in parsed YAML, mapping keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from strings(key)
            yield from strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from strings(value)


def split_expressions(text: str) -> tuple[list[str], list[str]]:
    """The ``${{ }}`` expressions in one string: the closed ones, then any left open.

    A ``}}`` inside a single-quoted literal does not end an expression. An
    escaped quote (two single quotes) closes the literal and opens it again, so
    it needs no case of its own. An expression with no end, which is also what
    an unclosed literal gives, runs to the end of the text and is returned
    separately, ``${{`` included, so that a caller can refuse it.
    """
    closed = []
    start = text.find("${{")
    while start != -1:
        position = start + 3
        in_literal = False
        while in_literal or not text.startswith("}}", position):
            if position >= len(text):
                return closed, [text[start:]]
            if text[position] == "'":
                in_literal = not in_literal
            position += 1
        closed.append(text[start + 3 : position])
        start = text.find("${{", position + 2)
    return closed, []


def _if_values(node: Any) -> Iterator[str]:
    """Every ``if:`` value, on a job, a step or anywhere else."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "if" and isinstance(value, str):
                yield value
            yield from _if_values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _if_values(value)


def secret_names(text: str, source: str = "workflow") -> set[str]:
    """Secret names that appear in any string of the parsed YAML, case-folded.

    YAML comments drop out. Text outside ``${{ }}`` still counts, so this can
    over-report a secret. It finds ``secrets.NAME`` and ``secrets['NAME']`` only;
    ``wholesale_secret_reads`` reports the reads that give no name.
    """
    names = []
    for value in strings(load_workflow(text, source)):
        names.extend(SECRET_DOT_ACCESS.findall(value))
        names.extend(name for _, name in SECRET_BRACKET_ACCESS.findall(value))
    return {name.casefold() for name in names}


def wholesale_secret_reads(text: str, source: str = "workflow") -> list[str]:
    """Uses of the ``secrets`` context in one workflow that do not name one secret.

    Reports three things:

    - a job-level ``secrets:`` that is not a mapping: ``inherit``, or any
      expression, since GitHub reads ``${{ 'inherit' }}`` as ``inherit``;
    - an expression that uses ``secrets`` other than as ``secrets.NAME`` or
      ``secrets['NAME']``;
    - an expression or string literal that never ends, whatever it holds, because
      it cannot be checked.

    An expression is any ``${{ }}`` in the parsed YAML, so YAML comments drop out
    but a shell comment inside ``run:`` counts, because GitHub evaluates it before
    the shell sees it. An ``if:`` value counts with or without ``${{ }}``. GitHub's
    parser refuses ``secrets`` in an ``if:``, so that part is only extra cover.

    It reads this one file: not the workflows or actions it calls, and not other
    contexts that carry a credential, such as ``github.token``.
    """
    return wholesale_secret_reads_in(load_workflow(text, source))


def wholesale_secret_reads_in(document: dict[str, Any]) -> list[str]:
    """``wholesale_secret_reads`` for a workflow that ``load_workflow`` already parsed."""
    found = []
    for name, job in (document.get("jobs") or {}).items():
        for key, value in job.items():
            if key.casefold() == "secrets" and not isinstance(value, dict):
                found.append(f"jobs.{name}.secrets: {value}")
    expressions = list(_if_values(document))
    for value in strings(document):
        closed, unterminated = split_expressions(value)
        expressions.extend(closed)
        found.extend(unterminated)
    # Inside an expression, `secrets` must be followed by one name:
    # `secrets.NAME` or `secrets['NAME']`. That rules out the object
    # filter `secrets.*`, which yields every secret value, a computed
    # index, and `secrets` passed whole to any function. A quote left
    # over opens a literal that never closes, in a bare `if:`.
    for expression in expressions:
        rest = HARMLESS.sub(" ", expression)
        if SECRETS_CONTEXT.search(rest) or "'" in rest:
            found.append(expression.strip())
    return found
