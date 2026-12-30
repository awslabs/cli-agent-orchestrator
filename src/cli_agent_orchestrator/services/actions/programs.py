"""Find the user's own ``git`` and ``gh``: one absolute path each, never from the project folder."""

import os
import shutil
from functools import cache
from pathlib import Path

from cli_agent_orchestrator.services.actions.models import Unmeasured


def find_program(name: str) -> str:
    """The first ``name`` on PATH. A relative entry, or one in this repository, isn't used."""
    try:
        directory = os.getcwd()
    except FileNotFoundError:
        directory = os.sep
    found = _find(name, os.environ.get("PATH", os.defpath), directory)
    if found is None:
        code = "github_unavailable" if name == "gh" else "git_failed"
        raise Unmeasured(code, f"{name} was not found on PATH, outside this repository")
    return found


@cache
def _find(name: str, search: str, directory: str) -> str | None:
    here = Path(directory).resolve()
    project = next((path for path in (here, *here.parents) if (path / ".git").exists()), None)
    for entry in filter(os.path.isabs, search.split(os.pathsep)):
        found = shutil.which(name, path=entry)
        if found is None:
            continue
        places = (Path(entry).resolve(), Path(found).resolve())
        if project is None or not any(place.is_relative_to(project) for place in places):
            return found
    return None
