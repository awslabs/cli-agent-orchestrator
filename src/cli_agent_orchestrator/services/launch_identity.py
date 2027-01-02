"""Capture personal launch facts and assemble the terminal detail view."""

import os
import pwd
import socket
from typing import Any, List

from sqlalchemy.exc import SQLAlchemyError

from cli_agent_orchestrator.backends.base import TerminalBackend
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
from cli_agent_orchestrator.clients.database import read_launch_identity
from cli_agent_orchestrator.models.terminal import (
    LAUNCH_FACTS,
    LaunchIdentity,
    LaunchOwner,
    LaunchOwnerName,
    LaunchSnapshot,
    ProviderToolRule,
)
from cli_agent_orchestrator.security.auth import is_idp_configured
from cli_agent_orchestrator.utils.enforcement import enforcement_for, is_install_time


def _utf8(value: str) -> str | None:
    value.encode("utf-8")
    return value or None


def capture_launch_identity(
    backend: TerminalBackend,
    provider: str,
    tools: List[str] | None,
    ceiling: List[str] | None,
    personal_root: bool,
    *,
    kiro_launch_policy: bool = False,
    started_by_flow: bool = False,
) -> tuple[LaunchSnapshot, bool]:
    collection_failed = False
    personal_root = personal_root and not started_by_flow and not is_idp_configured()
    owner = None
    if personal_root:
        try:
            uid = os.geteuid()
            name = _utf8(pwd.getpwuid(uid).pw_name)
            if name:
                owner = LaunchOwner(uid=uid, name=name)
        except Exception:
            collection_failed = True
    try:
        host = _utf8(socket.gethostname())
    except Exception:
        host = None
        collection_failed = True
    backend_name = next(
        (
            name
            for cls, name in (
                (TmuxBackend, "tmux"),
                (HerdrBackend, "herdr"),
                (HerdrAppBackend, "herdr-app"),
            )
            if isinstance(backend, cls)
        ),
        None,
    )
    enforcement = enforcement_for(provider)
    rule: ProviderToolRule
    if kiro_launch_policy:
        rule = "native"
    elif is_install_time(provider):
        rule = "installed"
    elif provider == "hermes":
        rule = "provider_profile"
    elif tools is None:
        rule = "unknown"
    elif "*" in tools:
        rule = "unlimited"
    elif enforcement == "native":
        rule = "native"
    elif enforcement == "prompt":
        rule = "advisory"
    else:
        rule = "off"
    snapshot = LaunchSnapshot(
        owner=owner,
        parent="flow" if started_by_flow else "none" if personal_root else "unknown",
        host=host,
        backend=backend_name,
        configured_tools=tools,
        delegation_ceiling=ceiling,
        provider_rule=rule,
    )
    return snapshot, collection_failed


def terminal_launch_identity(terminal: dict[str, Any]) -> LaunchIdentity:
    uid = terminal.get("launch_uid")
    if not uid:
        return LaunchIdentity()
    try:
        launch = read_launch_identity(terminal["id"], uid)
    except (SQLAlchemyError, ValueError):
        return LaunchIdentity()
    if launch is None:
        return LaunchIdentity()
    snapshot, started_at, failed_at = launch
    known: dict[str, Any] = snapshot.model_dump(exclude={"owner"}, exclude_none=True)
    for choice in ("parent", "provider_rule"):
        if known[choice] == "unknown":
            del known[choice]
    if snapshot.owner:
        known["owner"] = LaunchOwnerName(name=snapshot.owner.name)
    if snapshot.parent not in ("launch", "unknown"):
        known["parent_launch_uid"] = known["parent_launch_name"] = "none"
    failure = (terminal.get("deferred_init_failure") or {}).get("kind")
    if started_at is not None:
        known["last_confirmed_state"] = "started"
        known["last_confirmed_at"] = started_at.replace(microsecond=0)
    elif failure != "interrupted_init" and (failure == "provider_init_error" or failed_at):
        known["last_confirmed_state"] = "launch_failed"
        if failed_at is not None:
            known["last_confirmed_at"] = failed_at.replace(microsecond=0)
    return LaunchIdentity(**known, not_recorded=[f for f in LAUNCH_FACTS if f not in known])
