"""A stand-in for ``claude``: reads its ``--settings`` file and sends OTLP protobuf log records.

usage: fake_claude.py [any claude flags] --settings FILE. It sends FAKE_RECORDS records (default 3).
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

SESSION = "11111111-2222-4333-8444-555555555555"


def put(target, name, value):
    item = target.add(key=name)
    kind = {bool: "bool_value", int: "int_value", float: "double_value"}.get(type(value))
    setattr(item.value, kind or "string_value", value)
    return item


def export(numbers, extra=None, event="api_request"):
    """One export request with the names that the real CLI sends (the probe of 30 Dec 2026)."""
    request = ExportLogsServiceRequest()
    logs = request.resource_logs.add()
    put(logs.resource.attributes, "service.name", "claude-code")
    put(logs.resource.attributes, "service.version", "2.1.358")
    scope = logs.scope_logs.add()
    scope.scope.name = "com.anthropic.claude_code.events"
    for number in numbers:
        now = time.time_ns()
        record = scope.log_records.add(time_unix_nano=now, observed_time_unix_nano=now)
        record.body.string_value = f"claude_code.{event}"
        values = {
            "event.name": event,
            "event.sequence": number,
            "session.id": SESSION,
            "model": "claude-opus-5-6",
            "input_tokens": 12,
            "output_tokens": 34,
            "cost_usd": 0.0125,
        }
        for name, value in {**values, **(extra or {})}.items():
            put(record.attributes, name, value)
    return request


def send(url, body, **headers):
    """The HTTP status, or 0 if nothing answered."""
    headers = {"Content-Type": "application/x-protobuf", **headers}
    request = urllib.request.Request(url, body, headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def url_of(path):
    with open(path, encoding="utf-8") as file:
        return json.load(file)["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"]


if __name__ == "__main__":
    if "--settings" in sys.argv:
        path = sys.argv[sys.argv.index("--settings") + 1]
        if os.path.isfile(path):
            body = export(range(int(os.environ.get("FAKE_RECORDS", "3"))))
            send(url_of(path), body.SerializeToString())
    print("fake claude ready")
