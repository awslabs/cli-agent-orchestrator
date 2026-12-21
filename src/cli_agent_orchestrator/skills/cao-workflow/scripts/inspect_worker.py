"""Inspect one installed profile while authoring. Never import this from a workflow."""

import argparse
import json
import logging
import sys

from yaml import YAMLError

from cli_agent_orchestrator.agent_plugins.mcp_delivery import grantable_server_names
from cli_agent_orchestrator.constants import PROVIDERS
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.utils.agent_profiles import (
    _read_agent_profile_source,
    load_agent_profile,
    parse_agent_profile_text,
)
from cli_agent_orchestrator.utils.delegation import resolve_delegate_tools
from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools


class _ProfileDiagnostics(logging.Handler):
    """Flag warnings without formatting records that can contain expanded values."""

    warned = False

    def emit(self, record: logging.LogRecord) -> None:
        self.warned = True


def _policy(profile: AgentProfile) -> dict:
    tools = resolve_allowed_tools(
        profile.allowedTools, profile.role, grantable_server_names(profile)
    )
    return {
        "allowedTools": tools,
        "delegateTools": resolve_delegate_tools(profile.delegateTools, profile.role, tools),
        "permissionMode": profile.permissionMode,
        "profile_provider": profile.provider,
    }


def inspect_worker(name: str, provider: str) -> dict:
    """Only the lookup key and explicit step provider become Python string literals."""
    if provider not in PROVIDERS:
        raise ValueError("Unknown step provider")
    policy = _policy(load_agent_profile(name))
    # Loading expands the managed .env. Never print a grant or provider that
    # acquired its value from that file, or expose the resolved prompt body.
    raw = parse_agent_profile_text(_read_agent_profile_source(name), name)
    if policy != _policy(raw):
        raise ValueError("Policy changed during resolution")
    return {"step_args": f"provider={provider!a}, agent={name!a}", **policy}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("provider", choices=PROVIDERS)
    args = parser.parse_args()
    # Only the standalone checker owns its logging. A legacy params block can
    # produce a warning containing the expanded profile name even on success.
    diagnostics = _ProfileDiagnostics()
    logging.basicConfig(level=logging.WARNING, handlers=[diagnostics], force=True)
    try:
        worker = inspect_worker(args.name, args.provider)
    except FileNotFoundError:
        parser.error("No installed worker by that name. Check the store and search again.")
    except (OSError, ValueError, RuntimeError, YAMLError):
        # Parser and storage errors may contain the profile text.
        parser.error("Cannot verify the profile and its tool policy. Check them before authoring.")
    if diagnostics.warned:
        print(
            "Profile warning. Review the source locally with 'cao profile validate'.",
            file=sys.stderr,
        )
    print(json.dumps(worker))


if __name__ == "__main__":
    main()
