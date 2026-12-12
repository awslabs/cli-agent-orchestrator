"""Resolve local, verified role-family identity for private memory scopes."""

import logging
import re
from typing import Optional

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import ephemeral_service
from cli_agent_orchestrator.services.settings_service import is_memory_role_family_enabled
from cli_agent_orchestrator.utils import agent_profiles

logger = logging.getLogger(__name__)
_FAMILY_SCOPE_ID = re.compile(r"role\.[a-z][a-z0-9_]{2,31}\Z")


def is_family_scope_id(scope_id: str) -> bool:
    return bool(_FAMILY_SCOPE_ID.fullmatch(scope_id))


def role_family_scope_id(profile_name: str) -> Optional[str]:
    if not is_memory_role_family_enabled():
        return None
    if agent_profiles.routes_to_ephemeral_store(profile_name):
        try:
            row = database.get_ephemeral_agent(profile_name)
        except Exception:
            logger.warning(
                "Unable to read ephemeral spec for role-family lookup: %r",
                profile_name,
                exc_info=True,
            )
            return ""
        if row is None:
            return None
        if row["state"] == "gc" and row.get("memory_family"):
            return f"role.{row['memory_family']}"
        spec = ephemeral_service._stored_spec(row)
        if spec is None:
            return ""
        return f"role.{spec.memory_family or spec.purpose}"
    try:
        profile = agent_profiles.load_agent_profile(profile_name)
    except FileNotFoundError:
        return None
    except ValueError:
        logger.debug("Invalid agent profile for role-family lookup: %r", profile_name)
        return None
    except Exception:
        logger.warning(
            "Unable to load agent profile for role-family lookup: %r", profile_name, exc_info=True
        )
        return ""
    if profile.memory is not None:
        return f"role.{profile.memory.family}"
    return None
