"""Opt-in, advisory audience and scope feedback for successful memory stores."""

import os
import re
from pathlib import Path
from typing import Any, Optional

from cli_agent_orchestrator.services import memory_service

AUDIENCES = {
    "global": "agents across projects via recall; eligible for startup injection",
    "project": "agents in this project via recall; eligible for startup injection",
    "session": "agents in this session via recall; eligible for startup injection",
    "agent": "agents with this profile via recall; not ordinarily auto-injected",
    "federated": "regular agents across projects on this machine via recall; not auto-injected",
}


def _looks_project_specific(content: str, terminal_context: Optional[dict]) -> bool:
    if not terminal_context:
        return False
    cwd = terminal_context.get("cwd") or terminal_context.get("working_directory")
    if not isinstance(cwd, str) or not cwd:
        return False

    checkout = os.path.realpath(cwd)
    if checkout == os.path.sep:
        return False
    if re.search(re.escape(checkout) + r"(?:[/\\]|\b)", content):
        return True

    remote = memory_service._git_remote_identity(Path(cwd))
    if remote:
        repo = remote.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if ":" in repo:
            repo = repo.rsplit(":", 1)[-1]
        if repo.endswith(".git"):
            repo = repo[:-4]
    else:
        repo = Path(checkout).name

    if len(repo) >= 4 and re.search(
        r"(?<![\w.-])" + re.escape(repo) + r"(?![\w.-])", content, re.I
    ):
        return True
    return False


def store_scope_feedback(
    *,
    scope: str,
    action: str,
    content: str,
    key: str,
    memory_type: str,
    tags: Optional[str],
    terminal_context: Optional[dict[str, Any]],
) -> dict[str, str]:
    """Return additive feedback only; never alter the write or the stored note."""
    audience = AUDIENCES.get(scope)
    if audience is None:
        return {}
    feedback = {"reach": f"{scope}: available to {audience}"}
    if (
        scope == "global"
        and action == "created"
        and _looks_project_specific(content, terminal_context)
    ):
        feedback["hint"] = (
            "This looks specific to the current project. Move it: "
            f"memory_store(content=original_content, scope='project', key={key!r}, "
            f"memory_type={memory_type!r}, tags={tags!r}); after success, "
            f"memory_forget(key={key!r}, scope='global')"
        )
    return feedback
