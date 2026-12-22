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
RESERVATION_SECONDS = 900
RESERVATION_RANGE = (60, 3_600)
MAX_HEAVY = 2
MAX_HEAVY_RANGE = (0, 16)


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


def _bounded(value: object, bounds: tuple[int, int]) -> int | None:
    low, high = bounds
    return value if type(value) is int and low <= value <= high else None


def reservation_seconds(settings: object) -> int | None:
    """The validated start reservation, or None when attempts are off or the value is invalid."""
    attempts = _attempts_block(settings)
    if attempts is None:
        return None
    return _bounded(attempts.get("reservation_seconds", RESERVATION_SECONDS), RESERVATION_RANGE)


def max_heavy(settings: object) -> int | None:
    """The validated heavy cap. Read only when attempts are on; None when invalid."""
    if _attempts_block(settings) is None:
        return None
    assert isinstance(settings, dict)
    return _bounded(settings["backlog"].get("max_heavy", MAX_HEAVY), MAX_HEAVY_RANGE)


def attempts_mode(settings: object, local_installation: bool) -> str:
    """Choose the slice 2 attempts mode: off, invalid_settings, read_only or effective."""
    if _attempts_block(settings) is None:
        return "off"
    if any(
        value is None
        for value in (
            external_ttl_seconds(settings),
            reservation_seconds(settings),
            max_heavy(settings),
        )
    ):
        return "invalid_settings"
    return "effective" if local_installation else "read_only"


def attempts_active(mode: str) -> bool:
    """The one gate for attempt DDL, routes, leaves and the attempts-off re-projection."""
    return mode in {"effective", "read_only"}


def mcp_enabled(settings: object, local_installation: bool) -> bool:
    """2c's agent principals and MCP tools: attempts effective and ``backlog.mcp.enabled`` true."""
    if attempts_mode(settings, local_installation) != "effective":
        return False
    assert isinstance(settings, dict)
    block = settings["backlog"].get("mcp")
    return isinstance(block, dict) and block.get("enabled") is True


# Slice 3 (3a-1): wakes. Every `backlog.wake.*` key is validated from 3a-1 on, so a settings file
# written for a later part fails closed the same way here. `late_ready_hours` (3a-2), `message`
# (3b) and `needs_you_feed` (3d) are validated and not used yet.
WAKE_INTEGERS = {
    "max_per_episode": (3, (1, 10)),
    "spacing_seconds": (1_800, (60, 86_400)),
    "min_interval_seconds": (300, (60, 3_600)),
    "max_items": (3, (1, 10)),
    "late_ready_hours": (6, (1, 168)),
}
WAKE_BOOLEANS = ("message", "needs_you_feed")
# The delivery paths this binary contains: none in 3a-1 and 3a-2, `hook` from 3c, `message` from 3b.
BUILT_PATHS: frozenset[str] = frozenset()


def _wake_block(settings: object) -> dict | None:
    if not isinstance(settings, dict):
        return None
    backlog = settings.get("backlog")
    if not isinstance(backlog, dict):
        return None
    block = backlog.get("wake")
    return block if isinstance(block, dict) else None


def _wake_not_an_object(settings: object) -> bool:
    """A `backlog.wake` key whose value isn't a JSON object, such as `"wake": "dry_run"`."""
    if not isinstance(settings, dict):
        return False
    backlog = settings.get("backlog")
    return isinstance(backlog, dict) and "wake" in backlog and not isinstance(backlog["wake"], dict)


def wake_numbers(settings: object) -> dict[str, int | bool] | None:
    """Every wake setting with its default, or None when any value is out of range or mistyped."""
    block = _wake_block(settings) or {}
    values: dict[str, int | bool] = {}
    for key, (default, bounds) in WAKE_INTEGERS.items():
        number = _bounded(block.get(key, default), bounds)
        if number is None:
            return None
        values[key] = number
    for key in WAKE_BOOLEANS:
        flag = block.get(key, False)
        if type(flag) is not bool:
            return None
        values[key] = flag
    return values


def _wakes(
    settings: object, attempts: str, numbers: dict, built: frozenset[str]
) -> tuple[str, str | None]:
    if _wake_not_an_object(settings):
        return "invalid_settings", None
    block = _wake_block(settings)
    if block is None or "mode" not in block or block["mode"] == "off":
        return "off", None
    mode = block["mode"]
    if type(mode) is not str or mode not in ("dry_run", "on") or wake_numbers(settings) is None:
        return "invalid_settings", None
    if attempts != "effective":
        return "unavailable", "attempts_not_effective"
    if mode == "dry_run":
        return "dry_run", None
    if numbers.get("mcp_enabled") != 1:
        # A real wake says "start one with backlog_start", which exists only behind 2c's flag.
        return "unavailable", "mcp_off"
    if not built:
        return "unavailable", "no_delivery_path"
    return "on", None


def wakes_mode(
    settings: object, attempts: str, numbers: dict, built: frozenset[str] = BUILT_PATHS
) -> str:
    """Choose the wake mode: off, invalid_settings, unavailable, dry_run or on (slice 3 §1.1).

    It reads only the settings dict the activation already loaded, the attempts mode and 2c's
    ``mcp_enabled`` number, so the server still makes one settings read.
    """
    return _wakes(settings, attempts, numbers, built)[0]


def wake_reason(
    settings: object, attempts: str, numbers: dict, built: frozenset[str] = BUILT_PATHS
) -> str | None:
    """Why the wake mode is `unavailable`; None for every other mode."""
    return _wakes(settings, attempts, numbers, built)[1]


def wakes_active(mode: str) -> bool:
    """The one gate for wake DDL, routes, the leaf, events and the pass."""
    return mode in {"dry_run", "on"}
