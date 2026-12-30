"""No content reaches the output: planted values in every place where text can hide."""

import json

import pytest

pytest.importorskip("opentelemetry.proto")

from test.telemetry.fake_claude import SESSION, export, put

from cli_agent_orchestrator.telemetry import claude_filter
from cli_agent_orchestrator.telemetry.claude_filter import _RECORD_CHECKS, filter_logs

PLANTS = [
    "please refactor the PLANT module",
    "/home/PLANT/secret.txt",
    "PLANT@example.com",
    "123456789012",
    "Error: PLANT not found",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/PLANT",
    "<REDACTED> PLANT",
    "claude-opus-5-6\nPLANT",
]


def text_of(request, facts=None):
    return json.dumps(filter_logs(request, facts or {})[0])


def clean(text):
    return "PLANT" not in text and "123456789012" not in text


def test_the_documented_metadata_is_kept_with_its_own_names_and_types():
    logs, count = filter_logs(export([7], {"success": "true"}), {"cao.terminal.id": "ab"})
    assert count == 1
    record = logs[0]["scopeLogs"][0]["logRecords"][0]
    values = {a["key"]: a["value"] for a in record["attributes"]}
    assert values["input_tokens"] == {"intValue": "12"}
    assert values["cost_usd"] == {"doubleValue": 0.0125}
    assert values["model"] == {"stringValue": "claude-opus-5-6"}
    assert values["success"] == {"stringValue": "true"}
    assert values["session.id"] == {"stringValue": SESSION}
    assert record["body"] == {"stringValue": "claude_code.api_request"}
    assert {"key": "cao.terminal.id", "value": {"stringValue": "ab"}} in logs[0]["resource"][
        "attributes"
    ]


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-5",
        "global.anthropic.claude-opus-5-6[1m]",
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    ],
)
def test_real_model_names_pass(model):
    assert model in text_of(export([0], {"model": model}))


@pytest.mark.parametrize("plant", PLANTS)
def test_a_known_field_with_text_in_it_is_dropped_by_name(plant):
    for name in _RECORD_CHECKS:
        out = text_of(export([0], {name: plant}))
        assert clean(out), name
        assert "cao.dropped.names" in out or "cao.dropped.other" in out, name


@pytest.mark.parametrize("plant", PLANTS)
def test_text_in_every_other_place(plant):
    request = export(
        [0], {"prompt": plant, "tool_input": plant, "error": plant, "user.email": plant}
    )
    logs = request.resource_logs[0]
    scope = logs.scope_logs[0]
    record = scope.log_records[0]
    logs.schema_url = scope.schema_url = plant
    scope.scope.version = plant
    put(scope.scope.attributes, "scope_text", plant)
    for name in ("service.name", "service.version", "os.type", "host.name", "team"):
        put(logs.resource.attributes, name, plant)
    record.body.string_value = record.severity_text = record.event_name = plant
    # Nested: a list in a map in a field that is allowed, and in one that is not.
    for name in ("model", "error.details"):
        nested = record.attributes.add(key=name).value.kvlist_value.values.add(key=plant)
        nested.value.array_value.values.add().string_value = plant
    record.attributes.add(key="tool_name").value.bytes_value = plant.encode()
    second = scope.log_records.add()
    second.body.kvlist_value.values.add(key=plant).value.string_value = plant
    second.trace_id = plant.encode()
    second.attributes.add(key=plant).value.string_value = plant  # Text as a name.
    scope2 = logs.scope_logs.add()
    scope2.scope.name = plant
    out = text_of(request)
    assert clean(out)
    for name in ("prompt", "tool_input", "error", "user.email", "body", "scope_text", "team"):
        assert f'"{name}"' in out  # The name only.


def test_unknown_names_are_bounded_and_the_rest_is_counted():
    request = export([0], {f"new_field_{i}": "x" for i in range(200)})
    attributes = {
        a["key"]: a["value"] for a in filter_logs(request, {})[0][0]["resource"]["attributes"]
    }
    assert len(attributes["cao.dropped.names"]["arrayValue"]["values"]) == claude_filter.MAX_NAMES
    assert int(attributes["cao.dropped.other"]["intValue"]) == 200 - claude_filter.MAX_NAMES


def test_too_many_records_or_groups_are_refused():
    with pytest.raises(ValueError):
        filter_logs(export(range(claude_filter.MAX_RECORDS + 1)), {})
    request = export([0])
    for _ in range(claude_filter.MAX_RECORDS):
        request.resource_logs.add()
    with pytest.raises(ValueError):
        filter_logs(request, {})
