"""Validation shared by profile launch and server defaults for provider context."""

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

logger = logging.getLogger(__name__)

CLAUDE_CACHE_TTL = "prompt_cache_ttl"
CLAUDE_COMPACT_TOKENS = "auto_compact_tokens"
CODEX_COMPACT_TOKENS = "model_auto_compact_token_limit"

SERVER_CONTEXT_DEFAULTS = {
    "claude_prompt_cache_ttl": None,
    "claude_auto_compact_tokens": None,
    "codex_auto_compact_tokens": None,
}

_CLAUDE_OPTIONS = {
    CLAUDE_CACHE_TTL: "claude_prompt_cache_ttl",
    CLAUDE_COMPACT_TOKENS: "claude_auto_compact_tokens",
}
_CODEX_OPTIONS = {
    CODEX_COMPACT_TOKENS: "codex_auto_compact_tokens",
    CLAUDE_CACHE_TTL: None,
}


def validate_context_value(key: str, value: object, path: str) -> None:
    """An unset value inherits. An explicit value must be usable by its provider."""
    if value is None:
        return
    if key == "claude_prompt_cache_ttl":
        if value not in ("5m", "1h"):
            raise ValueError(f"{path} must be '5m', '1h', or null")
        return
    minimum = 100_000 if key == "claude_auto_compact_tokens" else 1
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{path} must be an integer of at least {minimum}, or null")


def validate_profile_context(
    provider: str, profile: "AgentProfile | None", *, warn_ignored: bool = False
) -> None:
    """Validate context settings for the provider CAO will launch."""
    if profile is None:
        return
    for supported, section, options in (
        ("claude_code", "claudeConfig", _CLAUDE_OPTIONS),
        ("codex", "codexConfig", _CODEX_OPTIONS),
    ):
        values = getattr(profile, section, None)
        if not isinstance(values, dict):
            continue
        for profile_key, server_key in options.items():
            value = values.get(profile_key)
            if value is None:
                continue
            path = f"{section}.{profile_key}"
            if provider != supported:
                if warn_ignored:
                    logger.warning("Ignoring %s while launching %s", path, provider)
                continue
            if server_key is None:
                raise ValueError(f"{path} is unsupported; Codex has no cache TTL setting")
            validate_context_value(server_key, value, path)
