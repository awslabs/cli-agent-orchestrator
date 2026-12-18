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
