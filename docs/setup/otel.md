---
feature: otel
title: Set up OpenTelemetry for CAO
applies_to: cao agent send-message --json, cao-server --help, and GET /health
user_steps: [5, 8, 9]
consent_before: [1, 3, 4, 5, 6, 7, 9]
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

- Use macOS or Linux with Python 3.11+, uv, tmux, `lsof`, and a local CAO
  checkout with the [mock provider fixture](../mock-cli-provider.md).
- Run this smoke check on an isolated test instance with synthetic traffic
  only. Get the user's OK before starting it. Give it its own `CAO_HOME_DIR`,
  private loopback port and tmux socket, and use only the two `mock_cli`
  terminals created below.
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
2. Ask for the user's OK before creating the isolated instance, reinstalling its
   tool, changing its launch settings, starting the Collector, restarting the
   instance, creating the test terminals and sending the message, or undoing
   changes (steps 1, 3, 4, 5, 6, 7 and 9).
3. Hand steps 5, 8 and the collector portion of step 9 to the user. Any backend
   credentials or private package source configuration are also the user's.
4. Report environment variable names only. Never print or copy header values,
   dump the environment, show a key file, or run `cao env list`. Ask one
   question at a time.

> **User step.** Hand the marked action to the user and wait for confirmation.

## The steps at a glance

1. Start an isolated test instance and record its launch settings.
2. Find the server's Python and probe the build.
3. Install and verify the `otel` extra.
4. Prepare the server's exporter settings.
5. Start the local Collector.
6. Restart the server and check both exporters initialized.
7. Send one test message.
8. Read the span and counter in the Collector console.
9. Undo, if needed.

## 1. Start the isolated test instance

With the user's OK, run this smoke check on an isolated test instance with
synthetic traffic only. Use the two `mock_cli` terminals in step 7. Leave your
regular CAO sessions on their own instance. Set `CAO_SOURCE` to the absolute
path of your local CAO checkout and run this block to open a private shell.
Keep that shell for the remaining agent steps.

```bash
CAO_SOURCE='<absolute CAO checkout path>'
test -x "$CAO_SOURCE/test/providers/fixtures/bin/mock_cli" &&
  OTEL_TEST_DIR=$(mktemp -d "${TMPDIR:-/tmp}/cao-otel.XXXXXXXX") &&
  mkdir -m 700 "$OTEL_TEST_DIR/home" "$OTEL_TEST_DIR/tmux" &&
  env -i HOME="$OTEL_TEST_DIR/home" PATH="$PATH" USER="$(id -un)" SHELL="$(command -v bash)" \
    TERM="${TERM:-xterm}" LANG="${LANG:-C}" TMUX_TMPDIR="$OTEL_TEST_DIR/tmux" \
    OTEL_TEST_DIR="$OTEL_TEST_DIR" CAO_SOURCE="$CAO_SOURCE" bash --noprofile --norc
```

In the private shell, install the base package and start its server. Python
selects an unused loopback port. If another process claims it before CAO
starts, stop and choose a fresh port. Use the shared restart snippet to wait
for health after this first start as well as after every restart.

```bash
export CAO_HOME_DIR="$OTEL_TEST_DIR/cao"
export UV_TOOL_DIR="$OTEL_TEST_DIR/tools" UV_TOOL_BIN_DIR="$OTEL_TEST_DIR/bin"
export PATH="$UV_TOOL_BIN_DIR:$CAO_SOURCE/test/providers/fixtures/bin:$PATH"
CAO_API_PORT=$(python3 - <<'PY'
import socket

while True:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    if port not in (4317, 4318, 9889):
        print(port)
        break
PY
) || exit
export CAO_API_PORT

start_otel_test_server() {
  "$UV_TOOL_BIN_DIR/cao-server" --host 127.0.0.1 --port "$CAO_API_PORT" --terminal tmux \
    > "$OTEL_TEST_DIR/server.log" 2>&1 &
  OTEL_TEST_SERVER_PID=$!
}
stop_otel_test_server() {
  if jobs -pr | grep -Fxq "$OTEL_TEST_SERVER_PID"; then
    kill -TERM "$OTEL_TEST_SERVER_PID"
    wait "$OTEL_TEST_SERVER_PID" || [ "$?" -eq 143 ]
  fi
}

CAO_TUI_AUTOBUILD=0 uv tool install "$CAO_SOURCE" && start_otel_test_server
```

Record the test directory, port, launch settings and current log level. A
fresh private shell uses CAO's default INFO level. Use this record for undo.
Check the listener with [Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health).

**What you should see:** `server answers`. The PID in the health check matches
`OTEL_TEST_SERVER_PID`, and the command line points into the test tool
installation. Only continue with this instance.

## 2. Find the server's Python and probe the build

Follow [Find the server's Python](snippets.md#find-the-servers-python). Keep
`CAO_PY` and the listener PID for the restart comparison, and keep the
`ps -o args=` line local, as that section says. Then probe:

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
Stop the test server with `stop_otel_test_server` before reinstalling.

For the test instance created in step 1, run the local directory form below.
Use the same checkout and prefix the command with `CAO_TUI_AUTOBUILD=0` as in
step 1.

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

With the user's OK, prepare these settings in the test instance's private
launch shell:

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
appended by the exporter. A per-signal HTTP endpoint includes the corresponding
path. For other destinations, see the [OpenTelemetry deployment matrix](../otel-deployment.md).

In the private launch shell, check the loopback settings without printing them.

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

**What you should see:** `loopback OTLP/HTTP launch settings ready`. The interval
above is in milliseconds. The SDK normally exports metrics every 60 seconds.

## 5. Start the local Collector

> **User step.** Pending a real Collector run. In a private test directory,
> create a new `otel-config.yaml` with the block below. Use another directory
> if that name is taken. Keep the listener on loopback on the same machine,
> keep the console private, and leave its output out of pasted text. Confirm
> the two loopback ports are available before starting your installed Collector.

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
```

Expect empty output. `lsof` exits 1 when it finds no listeners. If it lists a
listener or prints an error, stop before running the next block.

```bash
otelcol validate --config ./otel-config.yaml &&
otelcol --config ./otel-config.yaml
```

**What you should see:** validation exits 0, then the foreground process starts
with a gRPC listener on `127.0.0.1:4317` and an HTTP listener on
`127.0.0.1:4318`. Leave that terminal open for step 8.

## 6. Restart the server

With the user's OK, run `stop_otel_test_server` if the test server is still
running, then run `start_otel_test_server` from the shell prepared in step 4.
Use [Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health).
The test instance's `server.log` contains the `Server logs: <path>` line from
launch. INFO records go to the file at that path.

**What you should see:** `server answers`, a matching server command line and a
new start time. At INFO, the server log file contains
`OTel telemetry enabled (service=cao, traces=http/protobuf, metrics=http/protobuf)`.
Check the startup line's metrics field if present. At WARNING, CAO suppresses
that INFO record. Look for the initialization warnings below and verify the
endpoint and protocol in step 4. After health and these checks pass, continue
to step 7 and require both signals in step 8 to confirm the setup.

If one of these startup messages appears, go back to the relevant step:

```text
OTEL_SDK_DISABLED=false but the OpenTelemetry SDK is not installed; telemetry stays off. Install the extra: pip install cli-agent-orchestrator[otel]
OTEL_SDK_DISABLED=false but the OpenTelemetry packages are not installed; telemetry stays off. Install the extra: pip install cli-agent-orchestrator[otel]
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

With the user's OK, create two `mock_cli` terminals on the test instance. The
second terminal records the first as its caller. Then send the synthetic
message as the worker. Omitting `--to` uses the recorded caller. Keep the UTC
dispatch time for the Collector check. Use `tmux attach -t cao-otel-smoke` from
the private shell to view the caller's pane, then detach with Ctrl-B followed
by D.

```bash
OTEL_TEST_WORKER=$(python3 - <<'PY'
import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen

base = "http://127.0.0.1:" + os.environ["CAO_API_PORT"]
params = {"agent_profile": "developer", "provider": "mock_cli",
          "working_directory": os.environ["OTEL_TEST_DIR"]}


def create(path, options):
    request = Request(base + path + "?" + urlencode(options), method="POST")
    with urlopen(request, timeout=60) as response:
        return json.load(response)


caller = create("/sessions", dict(params, session_name="otel-smoke"))
worker = create("/sessions/" + caller["session_name"] + "/terminals",
                dict(params, caller_id=caller["id"]))
assert caller["provider"] == worker["provider"] == "mock_cli"
assert worker["caller_id"] == caller["id"]
print(worker["id"])
PY
) && date -u +%Y-%m-%dT%H:%M:%SZ &&
  CAO_TERMINAL_ID="$OTEL_TEST_WORKER" \
  cao agent send-message 'OpenTelemetry smoke check. Reply locally with OK.' --json
```

**What you should see:** the result contains `"success": true` and
`"delivery": "delivered"`, and the caller's terminal shows the test message.
If the result is `"delivery": "queued"` or `"delivery": "in_progress"`, wait
for that delivery to appear in the caller's pane before checking export. Stop if
it fails to arrive. Send the test message once.

## 8. Read both signals in the Collector

> **User step.** Pending a real Collector run. Inspect the foreground Collector
> console privately after step 7. Confirm the fields and the count without
> sharing the console output.

**Expected fields** for the `debug` exporter with `verbosity: detailed`:

| Signal | Fields to check |
| --- | --- |
| Span | `Name` is `execute_tool send_message:send_message`. Resource `service.name` is `cao`. Attributes include `gen_ai.operation.name` with `execute_tool` and `gen_ai.conversation.id` with the test session's name. Match the span's session name and timestamp to the dispatch in step 7. |
| Metric | `Name` is `cao.orchestration.dispatches`. The metric is a `Sum` with `cao.orchestration.type` set to `send_message`. |

The counter adds up `send_message` dispatches across the server. Keep the
window between the baseline and the post-dispatch sample free of other
send-message traffic. A fresh test instance starts at zero for this label,
with no sample for it until the first dispatch. Periodic exports can repeat
the same cumulative value.

**What you should see:** the caller's pane shows the message from step 7. In
the Collector, expect a matching span and a one-dispatch increase on the
`send_message` counter (`1` on a fresh instance). Allow 15 seconds for a batch
of spans and a periodic metric export before consulting the table below.

## 9. Undo

With the user's OK, run `stop_otel_test_server` and restore the test instance's
launch settings from step 1, including its metric interval. If you added
`otel` in step 3, reinstall from the original requirements without the newly
added extra, using the same receipt route. Recheck the receipt, then start the
test instance with `start_otel_test_server` and run the
[shared health check](snippets.md#restart-the-server-and-wait-for-health).
After it answers, run `stop_otel_test_server` in the private shell. Use the
test directory recorded in step 1 to stop tmux. An absent socket or the
message `no server running on <socket>` for that socket means tmux is already
stopped. Stop and report any other tmux error.

```bash
stop_otel_test_tmux() {
  if [ -z "${OTEL_TEST_DIR:-}" ]; then
    printf '%s\n' 'Set OTEL_TEST_DIR to the test directory recorded in step 1.' >&2
    return 1
  fi

  local socket="$OTEL_TEST_DIR/tmux/tmux-$(id -u)/default"
  local reply attempt
  if [ -S "$socket" ] && ! reply=$(tmux -S "$socket" kill-server 2>&1) &&
     [ "$reply" != "no server running on $socket" ]; then
    printf '%s\n' "$reply" >&2
    return 1
  fi

  for attempt in {1..10}; do
    if [ ! -S "$socket" ]; then
      printf '%s\n' 'test tmux stopped'
      return 0
    fi
    if reply=$(tmux -S "$socket" list-sessions 2>&1); then
      sleep 1
    elif [ "$reply" = "no server running on $socket" ]; then
      printf '%s\n' 'test tmux stopped'
      return 0
    else
      printf '%s\n' "$reply" >&2
      return 1
    fi
  done

  printf '%s\n' 'test tmux is still running after 10 checks' >&2
  return 1
}
stop_otel_test_tmux
```

Only after the command prints `test tmux stopped`, exit the private shell and
remove the test directory from step 1. If tmux is still running after the
checks, keep the directory and report the failure.

> **User step.** In the foreground Collector terminal press Ctrl-C. Remove
> only the `otel-config.yaml` you created in step 5, if you no longer need it.

**What you should see:** `server answers` from the restored test instance and
the original receipt entries before you stop it. The Collector command returns to the
shell prompt. Report that the delivered test message and exported telemetry
already seen in the console cannot be recalled.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Server answers and export never starts | Telemetry is disabled in the server environment, or step 6 logged a missing dependency | Check step 4 and the server's interpreter in step 3, then restart |
| Server answers and `OTel telemetry init failed; continuing` appears | An invalid setting such as `http/json` | Read the exception locally to identify the setting, correct it and restart |
| Message delivered, server answers, collector has neither signal | Endpoint or transport mismatch | Match gRPC to port `4317` or HTTP/protobuf to `4318`. Check both per-signal overrides and the exporter log. gRPC aimed at HTTP can report `StatusCode.UNAVAILABLE` |
| Span appears without the counter | Metrics exporter stayed off, or the first metric export has yet to run | Check the startup line's metrics field if present. At WARNING, check the initialization warnings in step 6. Verify the metrics endpoint and protocol in step 4, then wait for the next export. |
| External backend reports 401 or 403 | External backend configuration | See the [OpenTelemetry deployment matrix](../otel-deployment.md). |

With gRPC aimed at an HTTP/1 listener, the SDK reported the following in the
loopback rehearsal. The endpoint, retry delay, and connection details vary.
The messages help identify a protocol mismatch when the caller still receives
the dispatch.

```text
Transient error StatusCode.UNAVAILABLE encountered while exporting traces to <endpoint>, retrying in <seconds>s. Error details: <details>
Failed to export traces to <endpoint>, error code: StatusCode.UNAVAILABLE, error details: <details>
```

## FAQ

**Can the agent do the whole thing?** The user starts and checks the Collector.
For other destinations, see the [OpenTelemetry deployment matrix](../otel-deployment.md).

**What leaves the server?** The debug Collector receives CAO trace and metric
records, including the session name, on loopback. The dispatch span records the
operation and conversation ID. Pointing CAO at any destination other than this
guide's loopback receiver is outside this guide.

## Report to the user

Report the server interpreter check, receipt result, selected transport, and
whether the caller's message, the span and the counter all appeared. Include any
pending Collector check and the undo steps. Keep header values and session
identifiers out of the report.
