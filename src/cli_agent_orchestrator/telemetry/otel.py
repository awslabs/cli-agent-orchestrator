"""OpenTelemetry SDK initialization for CAO.

Telemetry is **opt-in**. The SDK is installed only when ``OTEL_SDK_DISABLED`` is
explicitly set to ``"false"``. Any other value (including unset) leaves the
default no-op tracer in place, which is the behaviour the existing test suite
expects.

When enabled, the SDK is configured with:
  * a ``Resource`` carrying ``service.name=cao`` and the package version,
  * a ``BatchSpanProcessor`` exporting via OTLP/gRPC or OTLP/HTTP (protobuf),
  * a short shutdown timeout so FastAPI's lifespan teardown does not hang
    when the collector is unreachable.

Standard OTel environment variables are honoured:
  * ``OTEL_EXPORTER_OTLP_PROTOCOL`` and the per-signal
    ``OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`` / ``OTEL_EXPORTER_OTLP_METRICS_PROTOCOL``:
    ``grpc`` (default) or ``http/protobuf``. Any other value, such as
    ``http/json``, which the Python SDK does not support, is refused.
  * ``OTEL_EXPORTER_OTLP_ENDPOINT`` (default ``http://localhost:4317`` for gRPC,
    ``http://localhost:4318`` for HTTP)
  * ``OTEL_EXPORTER_OTLP_HEADERS`` (e.g. ``authorization=Bearer ...``)
"""

from __future__ import annotations

import importlib
import logging
import os
from importlib import metadata
from typing import Optional

logger = logging.getLogger(__name__)

# Module-level handle so shutdown_telemetry() can flush the same provider that
# init_telemetry() installed. None when telemetry is disabled.
_provider: Optional[object] = None
_meter_provider: Optional[object] = None
_SHUTDOWN_TIMEOUT_MS = 2_000

# OTLP protocol value -> the exporter package under opentelemetry.exporter.otlp.proto
_EXPORTER_PACKAGE_BY_PROTOCOL = {"grpc": "grpc", "http/protobuf": "http"}


def _telemetry_enabled() -> bool:
    """Return True only when OTEL_SDK_DISABLED is explicitly 'false'."""
    return os.environ.get("OTEL_SDK_DISABLED", "true").lower() == "false"


def _package_version() -> str:
    try:
        return metadata.version("cli-agent-orchestrator")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _otlp_protocol(signal_env_var: str) -> str:
    """Return the OTLP protocol for one signal, read as the OTel SDK reads it.

    The per-signal variable wins over ``OTEL_EXPORTER_OTLP_PROTOCOL``, an empty
    value counts as unset, and the default is ``grpc``.

    Raises:
        ValueError: the configured protocol is not one CAO can export with.
    """
    source = signal_env_var if os.environ.get(signal_env_var) else "OTEL_EXPORTER_OTLP_PROTOCOL"
    protocol = (os.environ.get(source) or "grpc").strip()
    if protocol not in _EXPORTER_PACKAGE_BY_PROTOCOL:
        raise ValueError(
            f"Unsupported OTLP protocol {protocol!r} in {source}; "
            f"CAO supports {', '.join(_EXPORTER_PACKAGE_BY_PROTOCOL)}"
        )
    return protocol


def _exporter_package(protocol: str) -> str:
    return f"opentelemetry.exporter.otlp.proto.{_EXPORTER_PACKAGE_BY_PROTOCOL[protocol]}"


def _exporter_module(protocol: str, signal: str) -> str:
    return f"{_exporter_package(protocol)}.{signal}_exporter"


def _missing_part(exc: ImportError, protocol: str) -> str:
    """Say what a failed telemetry import lacks: the protocol's exporter or the SDK.

    An install from before the HTTP exporter joined the ``otel`` extra has the
    SDK and the gRPC exporter but not the HTTP one.
    """
    package = _exporter_package(protocol)
    if exc.name == package or (exc.name or "").startswith(package + "."):
        return f"the OTLP {protocol} exporter ({package.replace('.', '-')}) is not installed"
    return "the OpenTelemetry SDK is not installed"


def init_telemetry(service_name: str) -> None:
    """Install the global OTel TracerProvider when telemetry is enabled.

    No-op when ``OTEL_SDK_DISABLED`` is not explicitly ``"false"``. Safe to call
    multiple times — only the first activation installs a provider.

    Raises:
        ValueError: an OTLP protocol variable names a protocol CAO cannot export
            with. Nothing is installed in that case.
    """
    global _provider
    if not _telemetry_enabled():
        logger.debug("OTel telemetry disabled (OTEL_SDK_DISABLED is not 'false')")
        return
    if _provider is not None:
        return
    # Resolve both signals before installing anything, so a bad metrics value
    # does not leave tracing on.
    traces_protocol = _otlp_protocol("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")
    metrics_protocol = _otlp_protocol("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL")

    # Imports are deferred so the OTel packages do not have to be loaded when
    # telemetry is off — keeps cold start fast and keeps test isolation simple.
    from opentelemetry import trace

    # The [otel] extra ships api+sdk+exporter together, but opentelemetry-api
    # can also arrive transitively via another package — in which case this
    # module imports fine while the SDK is still absent. Degrade to a logged
    # no-op rather than raising at enable-time.
    try:
        OTLPSpanExporter = importlib.import_module(
            _exporter_module(traces_protocol, "trace")
        ).OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        logger.warning(
            "OTEL_SDK_DISABLED=false but %s; "
            "telemetry stays off. Install the extra: pip install "
            "cli-agent-orchestrator[otel]",
            _missing_part(exc, traces_protocol),
        )
        return

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": _package_version(),
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _provider = provider

    # Metrics: install a MeterProvider that exports over the same OTLP
    # endpoint via PeriodicExportingMetricReader. Instrumented call sites emit
    # counters/gauges through the global meter; when telemetry is off, the
    # no-op meter swallows them.
    global _meter_provider
    try:
        from opentelemetry import metrics

        OTLPMetricExporter = importlib.import_module(
            _exporter_module(metrics_protocol, "metric")
        ).OTLPMetricExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(meter_provider)
        _meter_provider = meter_provider
    except ImportError as exc:
        # WARNING, not INFO: the console shows only WARNING and above, and the
        # operator asked for metrics.
        logger.warning(
            "OTel metrics stay off: %s; tracing continues. Install the extra: "
            "pip install cli-agent-orchestrator[otel]",
            _missing_part(exc, metrics_protocol),
        )
    except Exception:  # pragma: no cover - SDK extras may not be installed
        # Metrics are opt-in; missing the OTLP metrics extra shouldn't
        # break tracing. Operators that want metrics install the extra.
        logger.info("OTel metrics SDK unavailable; tracer-only mode")

    logger.info(
        "OTel telemetry enabled (service=%s, traces=%s, metrics=%s)",
        service_name,
        traces_protocol,
        metrics_protocol if _meter_provider is not None else "off",
    )


def shutdown_telemetry() -> None:
    """Flush and shut down the installed TracerProvider + MeterProvider.

    Bounded by ``_SHUTDOWN_TIMEOUT_MS`` to avoid hanging FastAPI's graceful
    shutdown when the collector is unreachable.
    """
    global _provider, _meter_provider
    for handle_attr in (_provider, _meter_provider):
        if handle_attr is None:
            continue
        try:
            flush = getattr(handle_attr, "force_flush", None)
            if callable(flush):
                flush(timeout_millis=_SHUTDOWN_TIMEOUT_MS)
            shutdown = getattr(handle_attr, "shutdown", None)
            if callable(shutdown):
                shutdown()
        except Exception:  # pragma: no cover - defensive, shutdown must not raise
            logger.exception("Error while shutting down OTel provider")
    _provider = None
    _meter_provider = None
