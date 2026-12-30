"""Helpers for managing CAO environment variables."""

import re
from collections.abc import Mapping

from dotenv import dotenv_values, set_key, unset_key

from cli_agent_orchestrator.constants import CAO_ENV_FILE

# ``${VAR}``, or its escape ``$${VAR}`` (exactly two dollar signs).
PLACEHOLDER_RE = re.compile(r"(?P<escape>(?<!\$)\$)?\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}")


def substitute_placeholders(text: str, values: Mapping[str, str]) -> str:
    """Replace each ``${VAR}`` in ``text`` whose name is in ``values``.

    ``$VAR`` and ``$$`` stay as written: a profile body is a prompt, and there
    they are shell code or a variable's name. ``string.Template`` replaces them
    too. ``$${VAR}`` gives a literal ``${VAR}``.
    """

    def replace(match: re.Match[str]) -> str:
        if match["escape"]:
            return match[0][1:]
        return values.get(match["name"], match[0])

    return PLACEHOLDER_RE.sub(replace, text)


def load_env_vars() -> dict[str, str]:
    """Load managed environment variables from the CAO .env file."""
    if not CAO_ENV_FILE.exists():
        return {}

    # A value is data. python-dotenv would also replace a ``${VAR}`` inside it, from the
    # file or from this process's environment, or with nothing.
    env_values = dotenv_values(CAO_ENV_FILE, interpolate=False)
    return {key: value for key, value in env_values.items() if value is not None}


def resolve_env_vars(raw_text: str) -> str:
    """Resolve ``${VAR}`` placeholders from the managed CAO .env file."""
    return substitute_placeholders(raw_text, load_env_vars())


def check_env_key(key: str) -> None:
    """Refuse a name that would not be read back from the ``.env`` file as given.

    The message leaves the name out: a mistyped ``KEY=VALUE`` holds a secret.

    Raises:
        ValueError: The name is empty, starts with ``'`` or a byte order mark,
            or has ``=``, ``#``, whitespace or a lone surrogate.
    """
    if not re.fullmatch(r"[^=#\s'\ufeff\ud800-\udfff][^=#\s\ud800-\udfff]*", key):
        raise ValueError(
            "Invalid env var name: it must not be empty, start with a single quote "
            "or a byte order mark, or contain '=', '#', whitespace or a lone surrogate."
        )


def set_env_var(key: str, value: str) -> None:
    """Create or update a managed environment variable."""
    check_env_key(key)
    CAO_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not CAO_ENV_FILE.exists():
        CAO_ENV_FILE.touch(mode=0o600, exist_ok=True)
    set_key(str(CAO_ENV_FILE), key, value)


def unset_env_var(key: str) -> None:
    """Remove a managed environment variable if the env file exists."""
    if not CAO_ENV_FILE.exists():
        return
    unset_key(str(CAO_ENV_FILE), key)


def list_env_vars() -> dict[str, str]:
    """Return the current managed environment variables."""
    return load_env_vars()
