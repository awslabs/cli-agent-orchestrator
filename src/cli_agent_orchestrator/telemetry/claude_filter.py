"""Keep the metadata of Claude Code's log records and nothing else.

The output is built new from an allowlist; nothing is copied through. Each kept field has a value
shape, because a field with a harmless name can still hold text. What does not fit is dropped: its
name is listed if the name is safe to show, otherwise it is only counted.
Field names: https://code.claude.com/docs/en/monitoring-usage.md#events
"""

import math
import re
from typing import Any, Callable, Iterable

MAX_RECORDS = 5_000
MAX_NAMES = 40
SCOPE = "com.anthropic.claude_code.events"

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# At most 11 digits, so that a 12-digit account number is never a "number".
_NUMBER_LIMIT = 10**11
_NUMBER_TEXT = re.compile(r"-?\d{1,11}(\.\d{1,12})?")
_NAME = re.compile(r"(?!.*\d{6})[a-z][a-z0-9_]{0,31}(\.[a-z0-9_]{1,31}){0,4}")


def _words(text: str) -> str:
    return "|".join(re.escape(word) for word in text.split())


_NUMBERS = """event.sequence prompt_length response_length input_tokens output_tokens
cache_read_tokens cache_creation_tokens cache_creation_5m_tokens cache_creation_1h_tokens cost_usd
cost_usd_micros duration_ms ttft_ms context_window_size attempt status_code total_attempts
total_retry_duration_ms tool_input_size_bytes tool_result_size_bytes num_hooks num_success
num_blocking num_non_blocking_error num_cancelled total_duration_ms pre_tokens post_tokens
total_tokens total_tool_uses""".split()
_FLAGS = """success is_built_in is_async model_swapped is_plugin has_hooks has_mcp managed_only
server_fallback_hop safe_mode""".split()
_MODEL = r"(?:[a-z-]{2,8}\.)?(?:anthropic\.)?claude-(?!.*\d{9})[a-z0-9.-]{1,48}(?::\d)?(?:\[1m\])?"
_CAMEL = r"[A-Z][A-Za-z]{1,31}"
_MODE = _words("default plan acceptEdits auto dontAsk bypassPermissions")
_DECIDED_BY = _words("config hook user_permanent user_temporary user_abort user_reject")
_SETTINGS = _words(
    "userSettings projectSettings localSettings flagSettings policySettings pluginHook merged"
)
_TEXTS = {
    "event.name": r"[a-z]{1,20}(?:_[a-z]{1,20}){0,5}",
    "event.timestamp": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z",
    "session.id": _UUID,
    "prompt.id": _UUID,
    "message.uuid": _UUID,
    "client_request_id": _UUID,
    "request_id": rf"req_[A-Za-z0-9]{{8,40}}|{_UUID}",
    "tool_use_id": r"toolu_[A-Za-z0-9_]{8,48}",
    "agent_id": r"a[0-9a-f]{8,32}",
    "parent_agent_id": r"a[0-9a-f]{8,32}",
    "app.version": r"\d{1,3}\.\d{1,3}\.\d{1,5}",
    "model": _MODEL,
    "canonical_model": _MODEL,
    "final_model": _MODEL,
    # Claude Code's own subsystems. A subagent's name is the user's text and has no underscore.
    "query_source": r"compact|[a-z]{1,16}(?:_[a-z]{1,16}){1,3}",
    "tool_name": rf"{_CAMEL}|mcp_tool|skill_tool|dynamic_tool|other_tool",
    "error_type": rf"{_CAMEL}(?::E[A-Z0-9]{{2,15}})?",
    "hook_event": rf"{_CAMEL}",
    "hook_type": _words("command prompt mcp_tool http agent"),
    "hook_source": _SETTINGS,
    "anthropic.provider": _words("firstParty bedrock vertex foundry anthropicAws mantle gateway"),
    "delivery.mode": "mid_turn",
    "command_source": _words("builtin custom mcp"),
    "decision": _words("accept reject sent_back"),
    "decision_type": _words("accept reject"),
    "decision_source": _DECIDED_BY,
    "source": _DECIDED_BY,
    "tool_source": _words("builtin mcp sdk_host_builtin_mcp"),
    "permission_mode": _MODE,
    "from_mode": _MODE,
    "to_mode": _MODE,
    "trigger": _words("auto manual shift_tab exit_plan_mode auto_gate_denied"),
    "request_status": _words("cancelled failed"),
    "speed": _words("fast normal"),
    "effort": _words("low medium high xhigh max"),
    "cache_ttl": _words("5m 1h"),
}
_RESOURCE = {
    "service.name": "claude-code",
    "service.version": _TEXTS["app.version"],
    "os.type": _words("linux darwin windows"),
    "host.arch": _words("amd64 arm64 x64 aarch64 x86_64"),
}

Check = Callable[[str, Any], bool]


def _number(kind: str, value: Any) -> bool:
    if kind == "string_value":
        return _NUMBER_TEXT.fullmatch(value) is not None
    return kind in ("int_value", "double_value") and (
        math.isfinite(value) and abs(value) < _NUMBER_LIMIT
    )


def _flag(kind: str, value: Any) -> bool:
    return kind == "bool_value" or (kind == "string_value" and value in ("true", "false"))


def _text(pattern: str) -> Check:
    fits = re.compile(pattern).fullmatch
    return lambda kind, value: kind == "string_value" and fits(value) is not None


_RECORD_CHECKS: dict[str, Check] = {
    **{name: _number for name in _NUMBERS},
    **{name: _flag for name in _FLAGS},
    **{name: _text(pattern) for name, pattern in _TEXTS.items()},
}
_RESOURCE_CHECKS: dict[str, Check] = {name: _text(pattern) for name, pattern in _RESOURCE.items()}


class Dropped:
    """The fields that were left out: safe names, and a count of all others."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.other = 0

    def add(self, name: str) -> None:
        if name in self.names:
            return
        if len(self.names) < MAX_NAMES and _NAME.fullmatch(name):
            self.names.add(name)
        else:
            self.other += 1


def attribute(name: str, value: Any) -> dict[str, Any]:
    """One OTLP JSON attribute. 64-bit integers are strings there."""
    if isinstance(value, bool):
        return {"key": name, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": name, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": name, "value": {"doubleValue": value}}
    if isinstance(value, list):
        return {
            "key": name,
            "value": {"arrayValue": {"values": [{"stringValue": v} for v in value]}},
        }
    return {"key": name, "value": {"stringValue": value}}


def _keep(attributes: Iterable[Any], checks: dict[str, Check], dropped: Dropped) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for item in attributes:
        kind = item.value.WhichOneof("value") or ""
        value = getattr(item.value, kind) if kind else None
        check = checks.get(item.key)
        if check is not None and item.key not in kept and check(kind, value):
            kept[item.key] = value
        else:
            dropped.add(item.key)
    return kept


def _record(record: Any, dropped: Dropped) -> dict[str, Any]:
    kept = _keep(record.attributes, _RECORD_CHECKS, dropped)
    out: dict[str, Any] = {
        "timeUnixNano": str(record.time_unix_nano),
        "observedTimeUnixNano": str(record.observed_time_unix_nano),
        "attributes": [attribute(name, value) for name, value in kept.items()],
    }
    if 0 < record.severity_number <= 24:
        out["severityNumber"] = int(record.severity_number)
    # The body repeats the event's name. Any other body is text.
    event = kept.get("event.name")
    if event and record.body.string_value == f"claude_code.{event}":
        out["body"] = {"stringValue": record.body.string_value}
    elif record.HasField("body"):
        dropped.add("body")
    if len(record.trace_id) == 16 and len(record.span_id) == 8:
        out.update(traceId=record.trace_id.hex(), spanId=record.span_id.hex())
    return out


def filter_logs(request: Any, facts: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """``(resourceLogs, record count)`` for one export request.

    ``facts`` are CAO's own attributes, added to each resource. Raises ``ValueError`` for a request
    with more than ``MAX_RECORDS`` records, or as many empty groups.
    """
    groups = len(request.resource_logs) + sum(len(r.scope_logs) for r in request.resource_logs)
    if groups > MAX_RECORDS:
        raise ValueError("too many groups")
    result: list[dict[str, Any]] = []
    count = 0
    for resource_logs in request.resource_logs:
        dropped = Dropped()
        kept = _keep(resource_logs.resource.attributes, _RESOURCE_CHECKS, dropped)
        scopes = []
        for scope_logs in resource_logs.scope_logs:
            count += len(scope_logs.log_records)
            if count > MAX_RECORDS:
                raise ValueError("too many records")
            records = [_record(record, dropped) for record in scope_logs.log_records]
            for item in scope_logs.scope.attributes:
                dropped.add(item.key)
            scope = {"name": SCOPE} if scope_logs.scope.name == SCOPE else {}
            scopes.append({"scope": scope, "logRecords": records})
        kept.update(facts)
        if dropped.names:
            kept["cao.dropped.names"] = sorted(dropped.names)
        if dropped.other:
            kept["cao.dropped.other"] = dropped.other
        attributes = [attribute(name, value) for name, value in kept.items()]
        result.append({"resource": {"attributes": attributes}, "scopeLogs": scopes})
    return result, count
