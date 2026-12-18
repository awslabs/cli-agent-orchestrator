"""Dependency-free backlog activation shared by the CLI and server."""


def configured_mode(settings: object) -> str:
    """Choose the shared server and CLI visibility mode from a settings snapshot."""
    if not isinstance(settings, dict):
        return "off"
    backlog = settings.get("backlog")
    if not isinstance(backlog, dict) or backlog.get("enabled") is not True:
        return "off"
    tasks = settings.get("tasks")
    if not isinstance(tasks, dict) or tasks.get("enabled") is not True:
        return "diagnostic"
    return "effective"


EXTERNAL_TTL_SECONDS = 900
EXTERNAL_TTL_RANGE = (60, 86_400)


def _attempts_block(settings: object) -> dict | None:
    if configured_mode(settings) != "effective":
        return None
    assert isinstance(settings, dict)
    attempts = settings["backlog"].get("attempts")
    if not isinstance(attempts, dict) or attempts.get("enabled") is not True:
        return None
    return attempts


def external_ttl_seconds(settings: object) -> int | None:
    """The validated external attempt TTL, or None when attempts are off or the value is invalid."""
    attempts = _attempts_block(settings)
    if attempts is None:
        return None
    value = attempts.get("external_ttl_seconds", EXTERNAL_TTL_SECONDS)
    low, high = EXTERNAL_TTL_RANGE
    if type(value) is not int or not low <= value <= high:
        return None
    return value


def attempts_mode(settings: object, local_installation: bool) -> str:
    """Choose the slice 2 attempts mode: off, invalid_settings, read_only or effective."""
    if _attempts_block(settings) is None:
        return "off"
    if external_ttl_seconds(settings) is None:
        return "invalid_settings"
    return "effective" if local_installation else "read_only"


def attempts_active(mode: str) -> bool:
    """The one gate for attempt DDL, routes, leaves and the attempts-off re-projection."""
    return mode in {"effective", "read_only"}
