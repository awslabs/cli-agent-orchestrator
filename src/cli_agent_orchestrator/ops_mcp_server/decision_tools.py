"""Same-user local decision controls on the operations stdio surface only."""

from typing import Any, Callable

from cli_agent_orchestrator.clients.schema_migrations import SchemaError
from cli_agent_orchestrator.decisions import operator, settings
from cli_agent_orchestrator.security.mcp_tool_gate import caller_is_bound


def _result(action: Callable[[], Any]) -> dict[str, Any]:
    try:
        return {"success": True, "data": action()}
    except ValueError as error:
        return {"success": False, "message": str(error)}
    except SchemaError as error:
        return {"success": False, "message": str(error)}
    except Exception:
        return {
            "success": False,
            "message": "Decision operation failed; check local settings and database",
        }


def register_decision_tools(mcp: Any) -> None:
    @mcp.tool
    def decisions_status() -> dict[str, Any]:
        """Read effective local decision settings, plus each decider's
        last outcome and its counts by reason over the last 24 hours."""
        return _result(operator.status)

    @mcp.tool
    def decisions_off() -> dict[str, Any]:
        """Halt all decision points and drain external requests."""
        result = _result(operator.off)
        if result["success"] and not result["data"]["success"]:
            result["success"] = False
            result["message"] = result["data"]["message"]
        return result

    @mcp.tool
    def decisions_set_point(point: str, state: str, decider: str | None = None) -> dict[str, Any]:
        """Set a point's state and installed decider name."""
        # The caller's posture is read at dispatch time, from the same predicate
        # the gate uses, and carried INTO the mutation: "a bound caller may not
        # lift a halt" has to be decided under the lock that protects the halt
        # marker, or an operator.off() landing between the gate's check and the
        # write is erased by it (#1062, independent review).
        posture = (
            settings.CallerPosture.BOUND if caller_is_bound() else settings.CallerPosture.OPERATOR
        )
        return _result(lambda: operator.set_point(point, state, decider, posture=posture))

    @mcp.tool
    def decisions_set_tier(provider: str, tier: str, model: str | None = None) -> dict[str, Any]:
        """Set a tier mapping; omit model to unset it."""
        return _result(lambda: settings.set_tier(provider, tier, model))

    @mcp.tool
    def decisions_set_exclusions(
        add: str | None = None, remove: str | None = None
    ) -> dict[str, Any]:
        """Add or remove one pinned installed profile."""
        return _result(lambda: settings.set_exclusions(add=add, remove=remove))

    @mcp.tool
    def decisions_list(
        point: str | None = None, since: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        """List content-free decision records."""
        return _result(lambda: operator.records(point=point, since=since, limit=limit))

    @mcp.tool
    def decisions_purge(
        before: str | None = None, all_records: bool = False, rotate_key: bool = False
    ) -> dict[str, Any]:
        """Purge by cutoff or all, optionally rotating the message hash key."""
        return _result(
            lambda: operator.purge(before=before, all_records=all_records, rotate=rotate_key)
        )
