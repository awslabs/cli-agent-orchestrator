"""Keep the metadata of Claude Code's log records and nothing else.

The output is built new from an allowlist; nothing is copied through. Each kept field has a value
rule, because a field with a harmless name can still hold text: a closed list (anything else becomes
``other``), or a strict shape. IDs have a shape only; what they mean is up to the sender.
A field that is left out is listed by name if Claude Code documents it, otherwise only counted.
"""

import calendar
import math
import re
import time
from typing import Any, Callable, Iterable

from cli_agent_orchestrator.telemetry import claude_names as names
from cli_agent_orchestrator.telemetry.coverage import Mark

MAX_RECORDS = 5_000
SCOPE = "com.anthropic.claude_code.events"

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# At most 11 digits, so that a 12-digit account number is never a "number".
_NUMBER_LIMIT = 10**11
_COUNT_TEXT = re.compile(r"[0-9]{1,11}")
_AMOUNT_TEXT = re.compile(r"[0-9]{1,11}(\.[0-9]{1,17})?")
_DAY = 86_400 * 10**9


def _words(text: str) -> str:
    return "|".join(re.escape(word) for word in text.split())


_COUNTS = """event.sequence prompt_length response_length input_tokens output_tokens
cache_read_tokens cache_creation_tokens cache_creation_5m_tokens cache_creation_1h_tokens
cost_usd_micros context_window_size attempt status_code total_attempts tool_input_size_bytes
tool_result_size_bytes num_hooks num_success num_blocking num_non_blocking_error num_cancelled
pre_tokens post_tokens total_tokens total_tool_uses""".split()
_AMOUNTS = "cost_usd duration_ms ttft_ms total_retry_duration_ms total_duration_ms".split()
_FLAGS = """success is_built_in is_async model_swapped is_plugin has_hooks has_mcp managed_only
server_fallback_hop safe_mode""".split()
_MODEL = re.compile(
    r"((global|us|eu|apac|au)\.)?(anthropic\.)?"
    r"claude-((opus|sonnet|haiku|fable)-[0-9]{1,2}(-[0-9]{1,2})?|3(-[57])?-(opus|sonnet|haiku))"
    r"([@-]20[0-9]{6})?(-v[0-9](:[0-9])?)?(\[1m\])?"
)
_MODE = _words("default plan acceptEdits auto dontAsk bypassPermissions")
_DECIDED_BY = _words("config hook user_permanent user_temporary user_abort user_reject")
_SETTINGS = _words(
    "userSettings projectSettings localSettings flagSettings policySettings pluginHook merged"
)
_TEXTS = {
    "event.timestamp": r"[0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}(?:\.[0-9]{3})?Z",
    "session.id": _UUID,
    "prompt.id": _UUID,
    "message.uuid": _UUID,
    "client_request_id": _UUID,
    "request_id": rf"req_[A-Za-z0-9]{{8,40}}|{_UUID}",
    "tool_use_id": r"toolu_[A-Za-z0-9_]{8,48}",
    "agent_id": r"a[0-9a-f]{8,32}",
    "parent_agent_id": r"a[0-9a-f]{8,32}",
    "app.version": r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,5}",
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

# The value to keep, or None.
Rule = Callable[[str, Any], Any]


def _number(text: re.Pattern[str], whole: bool) -> Rule:
    def rule(kind: str, value: Any) -> Any:
        if kind == "string_value":
            return value if text.fullmatch(value) else None
        if kind not in ("int_value", "double_value") or not math.isfinite(value):
            return None
        return value if 0 <= value < _NUMBER_LIMIT and not (whole and value % 1) else None

    return rule


def _flag(kind: str, value: Any) -> Any:
    known = kind == "bool_value" or (kind == "string_value" and value in ("true", "false"))
    return value if known else None


def _text(pattern: str) -> Rule:
    fits = re.compile(pattern).fullmatch
    return lambda kind, value: value if kind == "string_value" and fits(value) else None


def _listed(known: Callable[[str], Any]) -> Rule:
    return lambda kind, value: value if kind == "string_value" and known(value) else "other"


def _error(value: str) -> bool:
    name, colon, code = value.partition(":")
    return name in names.ERRORS and (code in names.ERROR_CODES or not colon)


def _query_source(kind: str, value: Any) -> str:
    if kind != "string_value":
        return "other"
    if value.startswith("repl_main_thread"):  # The name of an output style can follow.
        return "repl_main_thread"
    return value if value in names.QUERY_SOURCES else "other"


_RECORD_RULES: dict[str, Rule] = {
    **{name: _number(_COUNT_TEXT, True) for name in _COUNTS},
    **{name: _number(_AMOUNT_TEXT, False) for name in _AMOUNTS},
    **{name: _flag for name in _FLAGS},
    **{name: _text(pattern) for name, pattern in _TEXTS.items()},
    **{name: _listed(_MODEL.fullmatch) for name in ("model", "canonical_model", "final_model")},
    "event.name": _listed(names.EVENTS.__contains__),
    "tool_name": _listed(names.TOOLS.__contains__),
    "hook_event": _listed(names.HOOKS.__contains__),
    "error_type": _listed(_error),
    "query_source": _query_source,
    "cache_outcome": _listed(names.CACHE_OUTCOMES.__contains__),
}
_RESOURCE_RULES: dict[str, Rule] = {name: _text(pattern) for name, pattern in _RESOURCE.items()}
_DOCUMENTED = names.NOT_KEPT | _RECORD_RULES.keys() | _RESOURCE_RULES.keys()


def attribute(name: str, value: Any) -> dict[str, Any]:
    """One OTLP JSON attribute. 64-bit integers are strings there."""
    if isinstance(value, bool):
        return {"key": name, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": name, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": name, "value": {"doubleValue": value}}
    if isinstance(value, list):
        values = [{"stringValue": text} for text in value]
        return {"key": name, "value": {"arrayValue": {"values": values}}}
    return {"key": name, "value": {"stringValue": value}}


def _keep(attributes: Iterable[Any], rules: dict[str, Rule], dropped: list[str]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for item in attributes:
        kind = item.value.WhichOneof("value") or ""
        rule = rules.get(item.key)
        value = rule(kind, getattr(item.value, kind)) if rule and kind else None
        if value is None or item.key in kept:
            dropped.append(item.key)
        else:
            kept[item.key] = value
    return kept


def _plausible(nanoseconds: int, now: int) -> bool:
    return now - 7 * _DAY <= nanoseconds <= now + _DAY


def _timestamp_fits(text: str, now: int) -> bool:
    try:
        seconds = calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return False
    return _plausible(seconds * 10**9, now)


def _record(record: Any, now: int, dropped: list[str]) -> tuple[dict[str, Any], Mark]:
    kept = _keep(record.attributes, _RECORD_RULES, dropped)
    if not _timestamp_fits(kept.get("event.timestamp", ""), now):
        if kept.pop("event.timestamp", None):
            dropped.append("event.timestamp")
    times = [record.time_unix_nano, record.observed_time_unix_nano]
    if not all(_plausible(value, now) for value in times):
        times = [value if _plausible(value, now) else now for value in times]
        kept["cao.time.replaced"] = True
    out: dict[str, Any] = {
        "timeUnixNano": str(times[0]),
        "observedTimeUnixNano": str(times[1]),
        "attributes": [attribute(name, value) for name, value in kept.items()],
    }
    if 0 < record.severity_number <= 24:
        out["severityNumber"] = int(record.severity_number)
    # The body repeats the event's name. Any other body is text.
    event = kept.get("event.name")
    if event in names.EVENTS and record.body.string_value == f"claude_code.{event}":
        out["body"] = {"stringValue": record.body.string_value}
    elif record.HasField("body"):
        dropped.append("body")
    if len(record.trace_id) == 16 and len(record.span_id) == 8:
        out.update(traceId=record.trace_id.hex(), spanId=record.span_id.hex())
    if "cao.time.replaced" in kept or not {"session.id", "event.sequence"} <= kept.keys():
        return out, None
    return out, (kept["session.id"], int(kept["event.sequence"]), record.time_unix_nano)


def filter_logs(
    request: Any, facts: dict[str, Any], now: int
) -> tuple[list[dict[str, Any]], list[Mark]]:
    """``(resourceLogs, one mark for each record)`` for one request that arrived at ``now``.

    ``facts`` are CAO's own attributes, added to each resource. Raises ``ValueError`` for a request
    with more than ``MAX_RECORDS`` records, or as many empty groups.
    """
    groups = len(request.resource_logs) + sum(len(r.scope_logs) for r in request.resource_logs)
    if groups > MAX_RECORDS:
        raise ValueError("too many groups")
    result: list[dict[str, Any]] = []
    marks: list[Mark] = []
    for resource_logs in request.resource_logs:
        dropped: list[str] = []
        kept = _keep(resource_logs.resource.attributes, _RESOURCE_RULES, dropped)
        scopes = []
        for scope_logs in resource_logs.scope_logs:
            if len(marks) + len(scope_logs.log_records) > MAX_RECORDS:
                raise ValueError("too many records")
            found = [_record(record, now, dropped) for record in scope_logs.log_records]
            marks += [mark for _, mark in found]
            dropped += [item.key for item in scope_logs.scope.attributes]
            scope = {"name": SCOPE} if scope_logs.scope.name == SCOPE else {}
            scopes.append({"scope": scope, "logRecords": [record for record, _ in found]})
        kept.update(facts)
        shown = _DOCUMENTED.intersection(dropped)
        if shown:
            kept["cao.dropped.names"] = sorted(shown)
        if other := sum(name not in shown for name in dropped):
            kept["cao.dropped.other"] = other
        attributes = [attribute(name, value) for name, value in kept.items()]
        result.append({"resource": {"attributes": attributes}, "scopeLogs": scopes})
    return result, marks
