"""Resolve local, verified role-family identity for private memory scopes."""

from typing import Optional

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import ephemeral_service
from cli_agent_orchestrator.services.settings_service import is_memory_role_family_enabled
from cli_agent_orchestrator.utils import agent_profiles


def role_family_scope_id(profile_name: str) -> Optional[str]:
    if not is_memory_role_family_enabled():
        return None
    if agent_profiles.routes_to_ephemeral_store(profile_name):
        row = database.get_ephemeral_agent(profile_name)
        if row is None:
            return None
        spec = ephemeral_service._stored_spec(row)
        if spec is None:
            return ""
        return f"role-{spec.memory_family or spec.purpose}"
    try:
        profile = agent_profiles.load_agent_profile(profile_name)
    except (FileNotFoundError, ValueError):
        return "" if profile_name.startswith("role-") else None
    if profile.memory is not None:
        return f"role-{profile.memory.family}"
    return "" if profile_name.startswith("role-") else None
