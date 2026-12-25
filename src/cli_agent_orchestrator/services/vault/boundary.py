"""Canonical logical-boundary matching for vault-relative paths."""

from __future__ import annotations

import fnmatch
import unicodedata
from collections.abc import Sequence

from cli_agent_orchestrator.services.vault.config import ALWAYS_EXCLUDED_PATTERNS


def normalize_relpath(relpath: str) -> str:
    """Return one NFC POSIX relative path without ambiguous components."""
    normalized = unicodedata.normalize("NFC", relpath.replace("\\", "/"))
    components = normalized.split("/")
    if (
        not normalized
        or normalized.startswith("/")
        or any(component in {"", ".", ".."} for component in components)
    ):
        raise ValueError("path must be a non-empty relative component path")
    return normalized


def is_supported_relpath(relpath: str) -> bool:
    """Return whether ``relpath`` has one unambiguous canonical representation."""
    try:
        normalize_relpath(relpath)
    except ValueError:
        return False
    return True


def relpath_within_folder(relpath: str, folder: str) -> bool:
    """Return whether ``relpath`` is equal to or below ``folder`` by component."""
    path_components = normalize_relpath(relpath).split("/")
    folder_components = normalize_relpath(folder).split("/")
    return path_components[: len(folder_components)] == folder_components


def is_excluded_relpath(relpath: str, exclude: Sequence[str], *, is_dir: bool = False) -> bool:
    """Apply directory exclusions to a directory or a file's ancestors."""
    folded_path = normalize_relpath(relpath).casefold()
    directory_path = folded_path if is_dir else folded_path.rpartition("/")[0]
    patterns = tuple(
        unicodedata.normalize("NFC", pattern.replace("\\", "/")).casefold()
        for pattern in (*ALWAYS_EXCLUDED_PATTERNS, *exclude)
    )
    return any(_posix_glob_matches(folded_path, pattern, directory_path) for pattern in patterns)


def _fnmatch_path(path: str, pattern: str) -> bool:
    if fnmatch.fnmatchcase(path, pattern):
        return True
    stripped = pattern
    while stripped.startswith("**/"):
        stripped = stripped[3:]
        if fnmatch.fnmatchcase(path, stripped):
            return True
    return False


def _posix_glob_matches(path: str, pattern: str, directory_path: str) -> bool:
    if pattern.endswith("/"):
        directory = pattern.rstrip("/")
        if not directory or not directory_path:
            return False
        if "/" not in directory:
            return any(
                component == directory or fnmatch.fnmatchcase(component, directory)
                for component in directory_path.split("/")
            )
        return (
            directory_path == directory
            or directory_path.startswith(f"{directory}/")
            or _fnmatch_path(directory_path, directory)
            or _fnmatch_path(directory_path, f"{directory}/*")
        )
    if "/" not in pattern and any(
        fnmatch.fnmatchcase(component, pattern) for component in path.split("/")
    ):
        return True
    return _fnmatch_path(path, pattern)
