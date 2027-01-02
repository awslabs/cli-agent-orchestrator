"""No content reaches the output: planted values in every place where text can hide."""

import json
import time

import pytest

pytest.importorskip("opentelemetry.proto")

from test.telemetry.fake_claude import SESSION, export, put

from cli_agent_orchestrator.telemetry import claude_filter
from cli_agent_orchestrator.telemetry.claude_filter import _RECORD_RULES

PLANTS = [
    "please refactor the PLANT module",
    "/home/PLANT/secret.txt",
    "PLANT@example.com",
    "123456789012",
    "Error: PLANT not found",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/PLANT",
    "claude-opus-5-6\nPLANT",
    # Text with the shape of an event, a tool, an error, a query source, a model.
    "planted_name",
    "PlantedName",
    "Error:EPLANT",
    "claude-planted-5",
    "claude-opus-5-6-123456789012",
]


def filter_logs(request, now=None):
    return claude_filter.filter_logs(request, {"cao.manual.id": "ab"}, now or time.time_ns())


def text_of(request):
    return json.dumps(filter_logs(request)[0])


def clean(text):
    return "plant" not in text.lower() and "123456789012" not in text


def parts(request, now=None):
    """The resource's attributes, the first record, and that record's attributes."""
    logs = filter_logs(request, now)[0][0]
    record = logs["scopeLogs"][0]["logRecords"][0]
    both = (logs["resource"]["attributes"], record["attributes"])
    resource, values = ({a["key"]: a["value"] for a in found} for found in both)
    return resource, record, values


def test_the_documented_metadata_is_kept_with_its_own_names_and_types():
    more = {"success": "true", "tool_name": "Bash", "error_type": "Error:ENOENT"}
    source = {"query_source": "repl_main_thread:PLANT", "cache_outcome": "hit"}
    resource, record, values = parts(export([7], {**more, **source}))
    assert values["input_tokens"] == {"intValue": "12"}
    assert values["cost_usd"] == {"doubleValue": 0.0125}
    texts = {"model": "claude-opus-5-6", "session.id": SESSION, **more}
    texts.update(query_source="repl_main_thread", cache_outcome="hit")
    assert {name: values[name]["stringValue"] for name in texts} == texts
    assert record["body"] == {"stringValue": "claude_code.api_request"}
    assert resource["cao.manual.id"] == {"stringValue": "ab"}
    assert "cao.dropped.names" not in resource and "cao.time.replaced" not in values
    assert "cao.dropped.other" not in resource


@pytest.mark.parametrize(
    "source, outcome, kept_source, kept_outcome",
    [
        ("generate_session_title", "cold", "generate_session_title", "cold"),
        ("repl_main_thread", "hit", "repl_main_thread", "hit"),
        ("planted_name", "planted_name", "other", "other"),
    ],
)
def test_bedrock_api_request_metadata(source, outcome, kept_source, kept_outcome):
    extra = {"query_source": source, "cache_outcome": outcome, "anthropic.provider": "bedrock"}
    resource, _, values = parts(export([0], extra))
    assert values["query_source"] == {"stringValue": kept_source}
    assert values["cache_outcome"] == {"stringValue": kept_outcome}
    assert values["anthropic.provider"] == {"stringValue": "bedrock"}
    assert "cao.dropped.other" not in resource


def test_a_dropped_cache_outcome_is_named():
    request = export([0], {"cache_outcome": "hit"})
    record = request.resource_logs[0].scope_logs[0].log_records[0]
    put(record.attributes, "cache_outcome", "planted_name")  # Duplicate attribute.
    resource, _, values = parts(request)
    assert values["cache_outcome"] == {"stringValue": "hit"}
    assert resource["cao.dropped.names"] == {
        "arrayValue": {"values": [{"stringValue": "cache_outcome"}]}
    }
    assert "cao.dropped.other" not in resource


def test_trace_span_and_severity_are_kept():
    request = export([0])
    raw = request.resource_logs[0].scope_logs[0].log_records[0]
    raw.trace_id = bytes(range(1, 17))
    raw.span_id = bytes(range(1, 9))
    raw.severity_number = 9
    _, record, _ = parts(request)
    assert record["traceId"] == "0102030405060708090a0b0c0d0e0f10"
    assert record["spanId"] == "0102030405060708"
    assert record["severityNumber"] == 9


@pytest.mark.parametrize("trace_size,span_size", [(15, 8), (17, 8), (16, 7), (16, 9)])
def test_ids_with_wrong_lengths_are_dropped(trace_size, span_size):
    request = export([0])
    raw = request.resource_logs[0].scope_logs[0].log_records[0]
    raw.trace_id = bytes(range(trace_size))
    raw.span_id = bytes(range(span_size))
    _, record, _ = parts(request)
    assert "traceId" not in record
    assert "spanId" not in record


@pytest.mark.parametrize(
    "model",
    "claude-sonnet-5 claude-3-5-haiku-20241022 global.anthropic.claude-opus-5-6[1m] "
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0 claude-sonnet-4-5@20250929".split(),
)
def test_real_model_names_pass(model):
    assert model in text_of(export([0], {"model": model}))


@pytest.mark.parametrize("plant", PLANTS)
def test_text_in_a_known_field_is_left_out(plant):
    for name in _RECORD_RULES:
        out = text_of(export([0], {name: plant}))
        assert clean(out), name
        assert '"other"' in out or f'"{name}"' in out.split("cao.dropped.names")[1], name


@pytest.mark.parametrize("plant", PLANTS)
def test_text_in_every_other_place(plant):
    named = ("prompt", "tool_input", "error", "user.email")
    request = export([0], {name: plant for name in named}, event=plant)
    logs = request.resource_logs[0]
    scope = logs.scope_logs[0]
    record = scope.log_records[0]
    logs.schema_url = scope.schema_url = plant
    scope.scope.version = plant
    put(scope.scope.attributes, "planted_scope", plant)
    for name in ("service.name", "service.version", "os.type", "host.name", "plant"):
        put(logs.resource.attributes, name, plant)
    record.severity_text = record.event_name = plant
    # Nested: a list in a map in a field that is allowed, and in one that is not.
    for name in ("query_source", "error.details"):
        nested = record.attributes.add(key=name).value.kvlist_value.values.add(key=plant)
        nested.value.array_value.values.add().string_value = plant
    record.attributes.add(key="tool_name").value.bytes_value = plant.encode()
    second = scope.log_records.add()
    second.body.kvlist_value.values.add(key=plant).value.string_value = plant
    second.trace_id = plant.encode()
    second.attributes.add(key=plant).value.string_value = plant  # Text as a name.
    logs.scope_logs.add().scope.name = plant
    assert clean(text_of(request))
    resource = parts(request)[0]
    shown = [v["stringValue"] for v in resource["cao.dropped.names"]["arrayValue"]["values"]]
    assert {*named, "body", "host.name"} <= set(shown)
    # Not documented: planted_scope, plant, error.details and the second record's one.
    assert resource["cao.dropped.other"] == {"intValue": "4"}


@pytest.mark.parametrize("value", [-1, 3.75, float("nan"), 10**11, "-1", "3.5", "\u0663", "1e3"])
def test_counts_are_whole_numbers_from_zero(value):
    values = parts(export([0], {"event.sequence": value, "input_tokens": 7.0}))[2]
    assert "event.sequence" not in values and values["input_tokens"] == {"doubleValue": 7.0}
    cost = parts(export([0], {"cost_usd": value}))[2].get("cost_usd")
    assert bool(cost) == (value in (3.75, "3.5"))


def test_a_time_that_cannot_be_right_is_replaced_and_marked():
    now, request = time.time_ns(), export([0], {"event.timestamp": "2001-02-03T04:05:06.123Z"})
    assert "event.timestamp" not in parts(request, now)[2]
    request.resource_logs[0].scope_logs[0].log_records[0].time_unix_nano = 123456789012
    _, record, values = parts(request, now)
    assert record["timeUnixNano"] == str(now)
    assert values["cao.time.replaced"] == {"boolValue": True}
    good = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    assert parts(export([0], {"event.timestamp": good}))[2]["event.timestamp"]


def test_too_many_records_or_groups_are_refused():
    many = export([0])
    for _ in range(claude_filter.MAX_RECORDS):
        many.resource_logs.add()
    for request in (many, export(range(claude_filter.MAX_RECORDS + 1))):
        with pytest.raises(ValueError):
            filter_logs(request)
