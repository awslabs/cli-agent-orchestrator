"""Pass ``cao-stop-hook`` to one Claude Code conductor at launch (#1648).

``cao workplace init`` reads this before a CAO home exists, so importing it must create nothing.
"""

import json
import os
import shlex
import sys
from pathlib import Path

from cli_agent_orchestrator.utils.backlog_mode import BUILT_PATHS

# Claude Code's own limit for the hook. The program gives up after 3 seconds.
TIMEOUT_SECONDS = 10
MANAGED_SETTINGS = (
    Path("/etc/claude-code/managed-settings.json"),
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
)


def find_stop_hook() -> str | None:
    """The hook program of this installation, or None. One on PATH may belong to another CAO."""
    if "hook" not in BUILT_PATHS or not sys.executable:
        return None
    program = Path(sys.executable).with_name("cao-stop-hook")
    return str(program) if program.is_file() and os.access(program, os.X_OK) else None


def blocked_by_policy() -> bool:
    """Whether a managed policy file makes Claude Code ignore a hook passed at launch."""
    policy: dict = {}
    for path in MANAGED_SETTINGS:
        # Claude Code merges the parts after the file, in order of their names.
        for file in (path, *sorted(path.with_suffix(".d").glob("[!.]*.json"))):
            try:
                part = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            policy |= part if isinstance(part, dict) else {}
    return True in (policy.get("allowManagedHooksOnly"), policy.get("disableAllHooks"))


def stop_hook_settings(workplace: str) -> str:
    """The JSON for Claude Code's ``--settings``: this one Stop hook and nothing else."""
    from cli_agent_orchestrator.utils.mcp_resolution import cao_server_env

    program = find_stop_hook()
    if program is None:
        raise ValueError("this CAO install has no cao-stop-hook program")
    names = ("CAO_API_HOST", "CAO_API_PORT")
    address = [f"{k}={shlex.quote(v)}" for k, v in cao_server_env().items() if k in names]
    # Exit code 2 would keep the conductor from stopping, so a missing program must end well too.
    command = [*address, shlex.quote(program), "--workplace", shlex.quote(workplace), "|| true"]
    entry = {"type": "command", "command": " ".join(command), "timeout": TIMEOUT_SECONDS}
    return json.dumps({"hooks": {"Stop": [{"hooks": [entry]}]}})
