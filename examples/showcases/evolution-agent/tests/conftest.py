"""Shared setup of the kit tests: the kit folder on ``sys.path``, and git without user config.

The kit's modules are plain files, not an installed package, so the folder goes on ``sys.path``.
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    """Keep the user's git config out, so signing or hooks cannot change a test."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "evo-test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "evo-test@example.invalid")
