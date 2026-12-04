# OpenTelemetry Collector Deployment Matrix

CAO emits OTel spans + metrics from
[`cli_agent_orchestrator.telemetry`](../src/cli_agent_orchestrator/telemetry/).
Telemetry is **off by default**. Turning it on takes two things: the `otel`
extra installed into `cao-server`'s Python (see
[Install the `otel` extra](#install-the-otel-extra)), and
`OTEL_SDK_DISABLED=false` in the server's environment. Once on, the SDK honors
the standard OTel environment variables, so any
collector that speaks OTLP/gRPC or OTLP/HTTP (protobuf) works without code
changes.

This page documents the supported transports + auth modes and gives
copy-paste recipes for the common backends.

---

## Install the `otel` extra

A default install doesn't include the OpenTelemetry SDK. The `otel` extra in
`pyproject.toml` adds `opentelemetry-api`, `opentelemetry-sdk`,
`opentelemetry-exporter-otlp-proto-grpc` and
`opentelemetry-exporter-otlp-proto-http`. Without it, setting
`OTEL_SDK_DISABLED=false` changes nothing: `cao-server` logs
`OTEL_SDK_DISABLED=false but the OpenTelemetry SDK is not installed; telemetry stays off.`
and runs without telemetry.

An install made before the HTTP exporter joined the extra has the first three
packages only. gRPC export still works, but asking for `http/protobuf` makes
`cao-server` log a warning that the OTLP http/protobuf exporter
(`opentelemetry-exporter-otlp-proto-http`) is not installed. If metrics ask for
it, metrics stay off and tracing continues. If traces ask for it, telemetry
stays off, gRPC metrics included. Reinstall the extra as below to fix it.

If `cao-server` runs from CAO's uv tool environment (its Python's `sys.prefix`
equals `$(uv tool dir)/cli-agent-orchestrator`), reinstall that tool with the
extra, preserving the source and any version constraint or Git ref recorded in
uv's install receipt at `$(uv tool dir)/cli-agent-orchestrator/uv-receipt.toml`.
The commands below show unpinned examples; replace the source and add your
recorded constraint or ref if pinned:

```bash
# Git install (the README's install command):
uv tool install "cli-agent-orchestrator[otel] @ git+https://github.com/awslabs/cli-agent-orchestrator.git@main" --reinstall

# PyPI install:
uv tool install "cli-agent-orchestrator[otel]" --reinstall
```

With a moving ref such as `@main` or an unpinned PyPI source, this reinstall
can also upgrade CAO; use the commit or version recorded in the receipt to avoid that.
After the reinstall, the receipt records the extra.

1. This replaces what uv recorded for the install. Follow the
   [receipt-to-uv table](ephemeral-agents-agent-setup.md#3-install-the-decider-into-the-servers-python)
   to preserve the recorded CAO source (including a version constraint or Git
   ref), and every `--with` package. The table says to **stop and ask the user**
   if the CAO entry already lists extras; its source forms do not preserve them.
   Do not pass a receipt's `?rev=` Git ref directly to uv; convert it to
   `@<ref>` as shown in the table.
2. If the receipt has index settings under `[tool.options]` (uv's recorded
   package-index options), **stop**: these examples do not carry those settings.
   Reinstall only after you can pass the matching uv index flags and confirm the
   source of every `--with` package; otherwise a private package could resolve
   from the default index.
3. In the current `cao update`, Git and unpinned PyPI tool upgrades reuse the
   receipt; a version-pinned PyPI update carries recorded extras into its new
   requirement, or stops before uv runs if it cannot preserve the install.
   Check again after updating, especially from an older CAO version (see
   [Updating CAO](updating.md)).

Check that the SDK imports in the uv tool's Python, then restart `cao-server`:

```bash
"$(uv tool dir)/cli-agent-orchestrator/bin/python" -c "import opentelemetry.sdk, opentelemetry.exporter.otlp.proto.grpc, opentelemetry.exporter.otlp.proto.http; print('ok')"
```

This check does not test a server running from a different Python. For a pip
install, run `pip install 'cli-agent-orchestrator[otel]'` in the server's Python
environment; for a source checkout, add `--extra otel` to the flags you already
sync with (for example, `--all-extras`), or run `uv sync --inexact --extra otel`
to keep other installed packages. Verify the imports using that server's
Python before restarting it.

---

## Transport × auth matrix

|                   | gRPC (`:4317`)                    | HTTP/protobuf (`:4318`)               | HTTP/JSON                              |
|-------------------|-----------------------------------|---------------------------------------|----------------------------------------|
| **mTLS**          | `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` + `OTEL_EXPORTER_OTLP_CERTIFICATE` + `OTEL_EXPORTER_OTLP_CLIENT_KEY` + `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE` | `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` + cert env vars above | not supported (see below) |
| **Bearer token**  | `OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer ...` | `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` + same headers | not supported (see below) |
| **No auth (dev)** | default — endpoint defaults to `http://localhost:4317` | `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` + endpoint `http://localhost:4318` | not supported (see below) |

CAO's default exporter is gRPC (no auth) — what the FastAPI lifespan
installs when `OTEL_SDK_DISABLED=false` and no other vars are set.
Change transport, endpoint and auth settings via env vars only; no code changes
needed.

`OTEL_EXPORTER_OTLP_PROTOCOL` sets the transport for spans and metrics. To set
one signal on its own, use `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` or
`OTEL_EXPORTER_OTLP_METRICS_PROTOCOL`; it wins over the general variable. When
the two signals use different protocols, also set
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`,
because gRPC and HTTP listen on different ports. An HTTP per-signal endpoint is
used as given, so include `/v1/traces` or `/v1/metrics`. CAO
accepts `grpc` and `http/protobuf`. The OTel Python SDK has no HTTP/JSON
exporter, so CAO refuses `http/json` and any other value: `cao-server` logs
`OTel telemetry init failed; continuing` with an error that names the variable
and the value, and runs without telemetry.

---

## Backend recipes

### Datadog

```bash
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_PROTOCOL=grpc
export OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp.us5.datadoghq.com:4317
export OTEL_EXPORTER_OTLP_HEADERS="dd-api-key=$DD_API_KEY"
```

Datadog accepts OTLP/gRPC with `dd-api-key` as the auth header. The
service name comes from CAO's resource attribute (`service.name=cao`)
which the SDK sets automatically.

### Honeycomb

```bash
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_PROTOCOL=grpc
export OTEL_EXPORTER_OTLP_ENDPOINT=https://api.honeycomb.io
export OTEL_EXPORTER_OTLP_HEADERS="x-honeycomb-team=$HONEYCOMB_API_KEY"
```

Honeycomb accepts both gRPC and HTTP/protobuf. Use `x-honeycomb-team`
for the API key. For multi-environment setups, set
`x-honeycomb-dataset` to a non-default dataset.

### Grafana Cloud (Tempo / Mimir)

```bash
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-prod-us-central-0.grafana.net/otlp
export OTEL_EXPORTER_OTLP_HEADERS="authorization=Basic $(printf '%s' "$GRAFANA_INSTANCE_ID:$GRAFANA_API_KEY" | base64 | tr -d '\n')"
```

Grafana Cloud requires HTTP/protobuf in the standard signal pipeline.
Auth is HTTP Basic with the instance id as username and API key as
password. The `tr -d '\n'` matters on Linux: GNU `base64` breaks its output
every 76 characters, and the SDK drops a header whose value holds a newline,
logging a warning that quotes the header, credential included.

### Local OpenTelemetry Collector (sidecar)

For local dev or operator-managed collectors:

```bash
# Run the collector locally (e.g. via docker):
docker run --rm -p 4317:4317 -p 4318:4318 \
  -v $(pwd)/otel-config.yaml:/etc/otel-config.yaml \
  otel/opentelemetry-collector-contrib --config /etc/otel-config.yaml

# CAO points at the local collector:
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

A minimal `otel-config.yaml` that fans CAO spans + metrics to stdout:

```yaml
receivers:
  otlp:
    protocols:
      grpc:
      http:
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

### Self-hosted Jaeger (traces only)

```bash
export OTEL_SDK_DISABLED=false
export OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger-collector:4317
```

Jaeger accepts OTLP natively since v1.35; no translation layer
required. Metrics need a separate Prometheus / OpenTelemetry Collector
pipeline since Jaeger ingests traces only.

---

## Verifying the connection

After setting the env vars, restart CAO and trigger one inter-agent dispatch.
The send-message seam (`terminal_service.send_input`, which `handoff` /
`assign` / `send_message` all route through) is instrumented. From outside a
running session you can drive a dispatch with `cao session send`:

```bash
# Send a task to a running supervisor session that performs a handoff:
cao session send cao-my-session "hand off to the reviewer agent: verify"
```

Then check the backend for:

- an `execute_tool` span named `send_message:<orchestration_type>` carrying
  `gen_ai.operation.name` and `gen_ai.conversation.id`, and
- the `cao.orchestration.dispatches` counter (tagged with
  `cao.orchestration.type`) incrementing per dispatch.

The active trace context is also injected into the event dispatched to event plugins as a
W3C `traceparent`, so a downstream consumer can continue the same trace.

The `invoke_agent` and `chat` span helpers (with `cao.tier` / `gen_ai.request.model`
attributes) ship as a library for instrumenting agent- and model-level calls;
the dispatch seam above is the wiring included in this change.

If nothing arrives, check `cao-server` stderr — the OTel SDK logs
exporter retry attempts inline. The most common failures are:

- **Wrong endpoint protocol** — `localhost:4317` is gRPC, `localhost:4318`
  is HTTP. The gRPC exporter aimed at the HTTP port logs
  `StatusCode.UNAVAILABLE` errors. The `http/protobuf` exporter aimed at the
  gRPC port logs `Connection aborted.` with `BadStatusLine`, then
  `Failed to export spans batch due to timeout, max retries or shutdown`.
- **Missing auth header** — Datadog / Honeycomb / Grafana refuse silently
  on bad keys; check the backend's ingest log for 401/403.
- **TLS cert validation** — set `OTEL_EXPORTER_OTLP_CERTIFICATE` to a CA
  bundle when running against an internal collector with a self-signed
  cert.

---

## See also

- [OTel SDK env vars](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/) — upstream spec.
