"""Shared helpers for e2e tests that drive real Claude Code against a fake model.

``FAKE_KEY``, ``claude_binary`` and ``seed_claude_home`` are used by the
``fake_llm`` and ``claude_cao_server`` fixtures in ``conftest.py`` and by the
test modules that import those fixtures.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

# A fixed, obviously fake key. Claude Code asks once before it uses a custom
# key in interactive mode; it remembers the answer by the key's last 20 chars.
# Built at run time so no committed line looks like a key to the secret scanners.
FAKE_KEY = "sk-" + "ant-" + "fake-e2e-key-" + "0123456789abcdef"


def claude_binary() -> str:
    found = os.environ.get("CAO_E2E_CLAUDE_BIN") or shutil.which("claude")
    if not found:
        pytest.skip("claude CLI not installed")
    return found


def seed_claude_home(home: Path, base_url: str) -> None:
    """Point Claude Code at the fake model and pre-answer its first-run screens.

    CAO forwards only an allowlist of env vars into tmux panes (no
    ``ANTHROPIC_*``), so the endpoint goes in Claude's own settings ``env``
    block, which the CLI applies to itself at startup.
    """
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": base_url,
                    "ANTHROPIC_API_KEY": FAKE_KEY,
                    "DISABLE_TELEMETRY": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "DISABLE_ERROR_REPORTING": "1",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                },
            }
        )
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "customApiKeyResponses": {"approved": [FAKE_KEY[-20:]], "rejected": []},
                "bypassPermissionsModeAccepted": True,
            }
        )
    )
