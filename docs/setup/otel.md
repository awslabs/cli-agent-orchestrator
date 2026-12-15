---
feature: otel
title: Set up OpenTelemetry for CAO
applies_to: cao agent send-message --json, cao-server --help, and GET /health
user_steps: [5, 8, 9]
consent_before: [3, 4, 5, 6, 7, 9]
touches: [the server's Python, uv tool receipt, server launch environment, local collector config, test message]
undo: false
---

# Set up OpenTelemetry for CAO

Ask your agent to "set up OpenTelemetry and show me one CAO dispatch in a local
collector." See the [OpenTelemetry deployment matrix](../otel-deployment.md).

**Why a runbook.** The server can stay healthy while exporting nothing. The
`otel` extra has to be in the Python that runs `cao-server`. A flag set in the
agent's shell reaches the server only if that shell actually starts it. The
collector normally listens for gRPC on port `4317` and HTTP/protobuf on `4318`.
A mismatch can leave the dispatch working while exports fail. A backend can
also reject a bad header while CAO continues serving requests.

## Before you start

- Use macOS or Linux, a running CAO server you can restart, and a test session
  with an existing worker and its caller. The caller needs to be idle. The
  worker must have been created by that caller using `assign` or `handoff`.
  See [CLI orchestration](../control-planes.md#shell-cli).
- Use an existing OpenTelemetry Collector build that includes the `otlp`
  receiver and `debug` exporter. `otelcol` below is the executable name. If
  your installed distribution calls it `otelcol-contrib`, use that name in
  both commands. The [Collector configuration reference](https://opentelemetry.io/docs/collector/configuration/)
  describes the components.
- **Check before use.** The Collector start and console checks are pending a
  run with the user. The Linux rehearsal used a loopback OTLP/HTTP receiver to
  decode CAO's protobuf trace and metric requests from a `mock_cli` dispatch.

### Rules for the agent

1. Stop at the first failed check and report it.
2. Ask for the user's OK before reinstalling the tool, changing launch settings,
   starting the collector, restarting the server, dispatching a test message,
   or undoing changes (steps 3, 4, 5, 6, 7 and 9). Include any provider charges
   in the OK for step 7.
3. Hand steps 5, 8 and the collector portion of step 9 to the user. Any backend
   credentials or private package source configuration are also the user's.
4. Report environment variable names only. Never print or copy header values,
   dump the environment, show a key file, or run `cao env list`. Ask one
   question at a time.

> **User step.** Hand the marked action to the user and wait for confirmation.

## The steps at a glance

1. Record the existing launch settings.
2. Find the server's Python and probe the build.
3. Install and verify the `otel` extra.
4. Prepare the server's exporter settings.
5. Start the local Collector.
6. Restart the server and check both exporters initialized.
7. Send one test message.
8. Read the span and counter in the Collector console.
9. Undo, if needed.

## 1. Record the existing launch settings

Record the server address, how it was started, and whether telemetry was enabled.
Ask the operator to retain their existing launch command or service configuration
privately so they can restore the server's previous environment in step 9. Keep
only uncredentialed paths and the names of any settings that will change. This
guide changes the launch environment and leaves `settings.json` alone.

**What you should see:** an operator-confirmed server address and launch method,
and confirmation that the previous launch settings can be restored. Stop if the
operator cannot tell you how to restart the same server.

## 2. Find the server's Python and probe the build

Follow [Find the server's Python](snippets.md#find-the-servers-python). Keep
`CAO_PY` and the non-secret `ps` line for the restart comparison. Then probe:

```bash
"$(dirname "$CAO_PY")/cao-server" --help
cao agent send-message --help
```

**What you should see:** the shared check prints the same `cao` path twice.
Both help commands exit 0. The server help includes `--host` and `--port`, and
send-message help includes `--json` and `--to`.

## 3. Install and verify the `otel` extra

With the user's OK, follow [Check an add-on is in uv's receipt](snippets.md#check-an-add-on-is-in-uvs-receipt).
Save the original requirement forms for undo. Use the
[receipt-to-uv table](../ephemeral-agents-agent-setup.md#3-install-the-decider-into-the-servers-python)
with the [OTel reinstall instructions](../otel-deployment.md#install-the-otel-extra).
Preserve the source, version constraint or Git ref, and each `--with` requirement.
If you find other extras, private sources, or index options you cannot preserve,
stop and have the user handle the reinstall. For a non-uv-tool installation,
confirm its install method with the user first, then use the deployment matrix.
An unpinned source or moving ref can pick up a newer CAO build on reinstall.

For an existing uv tool install without the extra, these are the command forms
for a version-pinned PyPI package, a Git ref, or a local directory respectively.
Run the one matching the receipt, replacing placeholders. Carry over every
recorded `--with` or `--with-editable` argument. If the receipt says `editable`,
use `--editable '<recorded directory>[otel]'` for the local requirement.

```bash
uv tool install 'cli-agent-orchestrator[otel]==<recorded version>' --reinstall
uv tool install 'cli-agent-orchestrator[otel] @ git+<recorded URL>@<recorded ref>' --reinstall
uv tool install '<recorded directory>[otel]' --reinstall
```

If your plain PyPI requirement had no constraint, use
`uv tool install 'cli-agent-orchestrator[otel]' --reinstall`. If the receipt
already lists `otel`, start with the checks and reinstall only if they fail.

```bash
"$CAO_PY" -c 'from opentelemetry.sdk.metrics import MeterProvider; from opentelemetry.sdk.trace import TracerProvider; from opentelemetry.exporter.otlp.proto.grpc import trace_exporter, metric_exporter; from opentelemetry.exporter.otlp.proto.http import trace_exporter, metric_exporter; print("OTel SDK and both OTLP exporters import")'
```

**What you should see:** `OTel SDK and both OTLP exporters import`. For a uv
install, repeat the receipt check with `ADDON='otel'`. Expect `recorded` and
confirm `otel` is on the CAO requirement, with the original source and add-ons
still listed. Repeat both checks after `cao update` or a reinstall.

## 4. Prepare the server's exporter settings

With the user's OK, prepare these settings in the environment that will start
`cao-server`. For a foreground start, use the server's launch shell. For a
service, use its existing launch configuration and have the user apply any
changes that require their credentials. The following values are for a
credential-free loopback smoke test:

```bash
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
export OTEL_METRIC_EXPORT_INTERVAL=1000
unset OTEL_EXPORTER_OTLP_TRACES_PROTOCOL OTEL_EXPORTER_OTLP_METRICS_PROTOCOL
unset OTEL_EXPORTER_OTLP_TRACES_ENDPOINT OTEL_EXPORTER_OTLP_METRICS_ENDPOINT
unset OTEL_EXPORTER_OTLP_HEADERS OTEL_EXPORTER_OTLP_TRACES_HEADERS OTEL_EXPORTER_OTLP_METRICS_HEADERS
```

An unset `OTEL_SDK_DISABLED` or `true` leaves telemetry off. gRPC is the default
when no protocol variable is set. Each signal's protocol variable can override
the common setting. A common HTTP endpoint gets `/v1/traces` or `/v1/metrics`
appended by the exporter. If you set a per-signal HTTP endpoint for another
deployment, its URL must include the corresponding path. For an authenticated
backend, hand `OTEL_EXPORTER_OTLP_HEADERS` and any signal-specific headers to
its operator. Keep their values private.

In the foreground launch shell, check the loopback profile without printing its
settings. For a service, have the operator check the same predicates against
its prepared configuration privately.

```bash
if [ "$OTEL_SDK_DISABLED" = false ] &&
   [ "$OTEL_EXPORTER_OTLP_PROTOCOL" = http/protobuf ] &&
   [ "$OTEL_EXPORTER_OTLP_ENDPOINT" = http://127.0.0.1:4318 ] &&
   [ "$OTEL_METRIC_EXPORT_INTERVAL" = 1000 ] &&
   [ -z "${OTEL_EXPORTER_OTLP_TRACES_PROTOCOL+x}${OTEL_EXPORTER_OTLP_METRICS_PROTOCOL+x}" ] &&
   [ -z "${OTEL_EXPORTER_OTLP_TRACES_ENDPOINT+x}${OTEL_EXPORTER_OTLP_METRICS_ENDPOINT+x}" ] &&
   [ -z "${OTEL_EXPORTER_OTLP_HEADERS+x}${OTEL_EXPORTER_OTLP_TRACES_HEADERS+x}${OTEL_EXPORTER_OTLP_METRICS_HEADERS+x}" ]; then
  echo 'loopback OTLP/HTTP launch settings ready'
fi
```

**What you should see:** `loopback OTLP/HTTP launch settings ready`, or the
operator's confirmation of the same checks for the service. The interval above
is in milliseconds. The SDK normally exports metrics every 60 seconds.

## 5. Start the local Collector

> **User step.** In a test directory, create a new `otel-config.yaml` with the
> block below. Use another directory if that name is taken. Confirm the two
> loopback ports are available before starting your installed Collector.

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 127.0.0.1:4317
      http:
        endpoint: 127.0.0.1:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
    metrics:
      receivers: [otlp]
      exporters: [debug]
```

```bash
lsof -nP -iTCP:4317 -iTCP:4318 -sTCP:LISTEN
otelcol validate --config ./otel-config.yaml
otelcol --config ./otel-config.yaml
```

**What you should see:** `lsof` lists no listeners for the two ports. If it lists
one, stop before running the Collector. Validation exits 0. The foreground
process stays up and logs the gRPC listener on `127.0.0.1:4317` and HTTP on `127.0.0.1:4318`.
Leave that terminal open for step 8.

## 6. Restart the server

Use [Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health)
with the environment from step 4. Use the same server, address and interpreter
identified in step 2. The server prints `Server logs: <path>` at launch. Look
for the startup line there because INFO messages go to the log file. If the
restart disconnected your MCP client,
follow [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection)
and look for `send_message` in its tool list.

**What you should see:** `server answers`, a matching server command line and a
new start time. The INFO log contains
`OTel telemetry enabled (service=cao, traces=http/protobuf, metrics=http/protobuf)`.
This establishes initialization. Step 8 checks export.

If one of these startup messages appears, go back to the relevant step:

```text
OTEL_SDK_DISABLED=false but the OpenTelemetry SDK is not installed; telemetry stays off. Install the extra: pip install cli-agent-orchestrator[otel]
OTEL_SDK_DISABLED=false but the OTLP http/protobuf exporter (opentelemetry-exporter-otlp-proto-http) is not installed; telemetry stays off. Install the extra: pip install cli-agent-orchestrator[otel]
OTel metrics stay off: the OTLP http/protobuf exporter (opentelemetry-exporter-otlp-proto-http) is not installed; tracing continues. Install the extra: pip install cli-agent-orchestrator[otel]
OTel metrics setup failed; tracing continues
OTel telemetry init failed; continuing
ValueError: Unsupported OTLP protocol 'http/json' in OTEL_EXPORTER_OTLP_PROTOCOL; CAO supports grpc, http/protobuf
```

For a missing dependency, repeat step 3 in the server's Python. For a metrics
setup failure, inspect the exception locally and report the error class without
configuration values. For `http/json`, correct step 4. If a signal override set
the refused protocol, the same exception names that signal's protocol variable.

## 7. Send one test message

From the worker's shell inside the test session, send this synthetic message to
its idle caller. Omitting `--to` uses the recorded caller. An MCP-only worker can
call `send_message` with this same message and omit `receiver_id`.

```bash
cao agent send-message 'OpenTelemetry smoke check. Reply locally with OK.' --json
```

**What you should see:** the result contains `"success": true` and
`"delivery": "delivered"`, and the caller's terminal shows the test message.
If the result is `"delivery": "queued"` or `"delivery": "in_progress"`, wait
for that delivery to appear in the caller's pane before checking export. Stop if
it fails to arrive. Send the test message once.

## 8. Read both signals in the Collector

> **User step.** Watch the foreground Collector console after step 7. Confirm
> the span and metric below from the same test run. Read back these field names
> and the observed count. Keep identifiers and unrelated log contents private.

The debug exporter with `verbosity: detailed` prints the span's `Name` as
`execute_tool send_message:send_message`, under a resource with `service.name`
set to `cao`. The span's attributes include `gen_ai.operation.name` with
`execute_tool`, and `gen_ai.conversation.id` with the test session's name. The
metrics output has `Name: cao.orchestration.dispatches`, a `Sum` metric with
`cao.orchestration.type` set to `send_message`. Its count rises by `1` after
one delivered test message, or starts at `1` for this label in a fresh server
with no other send-message traffic. Periodic metric exports can repeat that
same cumulative value.

**What you should see:** the caller's pane shows the dispatch from step 7, and
the Collector prints the matching span and a one-dispatch increase on the
`send_message` counter. Allow 15 seconds for a batch of spans and a periodic
metric export before consulting the table below.

## 9. Undo

With the user's OK, restore the original server launch environment recorded in
step 1, including the original metric interval. If you added `otel` in step 3,
reinstall from the original requirements without that newly added extra, using
the same receipt route. Recheck the receipt before restarting. Restart via the
[shared health check](snippets.md#restart-the-server-and-wait-for-health).

> **User step.** In the foreground Collector terminal press Ctrl-C. Remove
> only the `otel-config.yaml` you created in step 5, if you no longer need it.

**What you should see:** `server answers` from the original server and the
original receipt entries when they apply. The Collector command returns to the
shell prompt. Report that the delivered test message and exported telemetry
already seen in the console cannot be recalled.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Server answers and export never starts | Telemetry is disabled in the server environment, or step 6 logged a missing dependency | Check step 4 and the server's interpreter in step 3, then restart |
| Server answers and `OTel telemetry init failed; continuing` appears | An invalid setting such as `http/json` | Read the exception locally to identify the setting, correct it and restart |
| Message delivered, server answers, collector has neither signal | Endpoint or transport mismatch | Match gRPC to port `4317` or HTTP/protobuf to `4318`. Check both per-signal overrides and the exporter log. gRPC aimed at HTTP can report `StatusCode.UNAVAILABLE` |
| Span appears without the counter | Metrics exporter stayed off, or the first metric export has yet to run | Check the startup line's metrics field and the metrics endpoint and protocol, then wait for the next export |
| External backend reports 401 or 403 | Header missing or rejected | Have the backend operator verify the header privately and inspect ingest logs |

With gRPC aimed at an HTTP/1 listener, the SDK reported the following in the
loopback rehearsal. The endpoint, retry delay, and connection details vary.
The messages help identify a protocol mismatch when the caller still receives
the dispatch.

```text
Transient error StatusCode.UNAVAILABLE encountered while exporting traces to <endpoint>, retrying in <seconds>s. Error details: <details>
Failed to export traces to <endpoint>, error code: StatusCode.UNAVAILABLE, error details: <details>
```

## FAQ

**Can the agent do the whole thing?** The user starts and checks the Collector
and handles any credentials. A loopback smoke test needs no backend account.

**What leaves the server?** The debug Collector receives CAO trace and metric
records, including the session name, on loopback. The dispatch span records the
operation and conversation ID. If you later point CAO at a remote backend, these
records go to that backend.

## Report to the user

Report the server interpreter check, receipt result, selected transport, and
whether the caller's message, the span and the counter all appeared. Include any
pending Collector check and the undo steps. Keep header values and session
identifiers out of the report.
