"""Helpers for finding secret reads in GitHub Actions workflows."""

import re
from typing import Any, Iterator

import yaml

SECRET_DOT_ACCESS = re.compile(r"\bsecrets\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
SECRET_BRACKET_ACCESS = re.compile(
    r"\bsecrets\s*\[\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\]", re.IGNORECASE
)


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def secret_names(text: str) -> set[str]:
    """Secret names that appear in any string of the parsed YAML, case-folded.

    YAML comments drop out. Text outside ``${{ }}`` still counts, so this can
    over-report a secret but does not miss one read by name.
    """
    names = []
    for value in _strings(yaml.safe_load(text)):
        names.extend(SECRET_DOT_ACCESS.findall(value))
        names.extend(name for _, name in SECRET_BRACKET_ACCESS.findall(value))
    return {name.casefold() for name in names}
