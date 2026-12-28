"""Tests for the OTel SDK initialization gate.

Telemetry must be opt-in: ``init_telemetry`` should be a no-op unless
``OTEL_SDK_DISABLED`` is explicitly ``"false"``. This protects the existing
1571-test suite from accidentally booting an exporter (and potentially
blocking on a missing collector) just because the OTel packages happen to be
importable.

The "enabled" path is verified via mocks rather than actually installing a
global TracerProvider, because OTel only allows the global provider to be set
once per process and we don't want this test to interfere with other test
modules that install their own.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from importlib.abc import MetaPathFinder
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.telemetry import init_telemetry
from cli_agent_orchestrator.telemetry import otel as otel_module
from cli_agent_orchestrator.telemetry import shutdown_telemetry

_PROTOCOL_ENV_VARS = (
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
)


@pytest.fixture(autouse=True)
def _reset_provider(monkeypatch):
    """Ensure each test starts with no installed provider and the gRPC default.

    The protocol variables are cleared so a value exported in the developer's
    shell cannot change which exporter a test builds.
    """
    for name in _PROTOCOL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    otel_module._provider = None
    otel_module._meter_provider = None
    yield
    otel_module._provider = None
    otel_module._meter_provider = None


class TestTelemetryDisabledByDefault:
    """The default behaviour must be no SDK installation, no exporter created."""

    def test_unset_env_is_noop(self):
        env = os.environ.copy()
        env.pop("OTEL_SDK_DISABLED", None)
        with patch.dict("os.environ", env, clear=True):
            init_telemetry("cao")
        assert otel_module._provider is None

    @pytest.mark.parametrize("value", ["true", "TRUE", "1", "", "yes"])
    def test_anything_other_than_explicit_false_is_noop(self, value: str):
        with patch.dict("os.environ", {"OTEL_SDK_DISABLED": value}):
            init_telemetry("cao")
        assert otel_module._provider is None

    def test_shutdown_with_no_provider_is_noop(self):
        # Must not raise even when init was never called.
        shutdown_telemetry()
        assert otel_module._provider is None


class TestTelemetryEnabledExplicitly:
    """``OTEL_SDK_DISABLED=false`` installs a provider exactly once.

    These tests intercept the OTel global setter so they don't pollute the
    process-wide TracerProvider that other test modules rely on.
    """

    def test_enabled_installs_provider(self):
        with (
            patch.dict("os.environ", {"OTEL_SDK_DISABLED": "false"}),
            patch("opentelemetry.trace.set_tracer_provider") as mock_set,
        ):
            init_telemetry("cao")
            assert mock_set.called
            assert otel_module._provider is not None

    def test_double_init_does_not_replace_provider(self):
        with (
            patch.dict("os.environ", {"OTEL_SDK_DISABLED": "false"}),
            patch("opentelemetry.trace.set_tracer_provider") as mock_set,
        ):
            init_telemetry("cao")
            first = otel_module._provider
            init_telemetry("cao")
            assert otel_module._provider is first
            # Provider was set once on first init, not again on second.
            assert mock_set.call_count == 1

    def test_shutdown_clears_module_handle(self):
        with (
            patch.dict("os.environ", {"OTEL_SDK_DISABLED": "false"}),
            patch("opentelemetry.trace.set_tracer_provider"),
        ):
            init_telemetry("cao")
            assert otel_module._provider is not None
            shutdown_telemetry()
            assert otel_module._provider is None


class TestPackageVersionFallback:
    def test_falls_back_to_zero_when_package_missing(self):
        from importlib import metadata

        with patch.object(
            otel_module.metadata, "version", side_effect=metadata.PackageNotFoundError
        ):
            assert otel_module._package_version() == "0.0.0"


class TestInitDegradesWhenSdkMissing:
    def test_enabled_but_sdk_import_fails_is_logged_noop(self, monkeypatch):
        import sys

        monkeypatch.setenv("OTEL_SDK_DISABLED", "false")
        otel_module._provider = None
        # Force the deferred SDK/exporter import to fail while opentelemetry-api
        # stays importable — exercises the degrade-to-logged-no-op branch.
        with patch.dict(
            sys.modules,
            {"opentelemetry.exporter.otlp.proto.grpc.trace_exporter": None},
        ):
            init_telemetry("cao-test")  # must not raise
        assert otel_module._provider is None  # no provider installed on degrade


@pytest.fixture
def built_exporters(monkeypatch):
    """Replace the four OTLP exporter classes with recording fakes.

    Each fake is a real SDK exporter that sends nothing, so ``init_telemetry``
    runs unchanged and the test reads which transport each signal was given.
    The global provider setters are patched so no test replaces the
    process-wide providers.
    """
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    built: list[str] = []

    def span_exporter(transport: str) -> type:
        class _Fake(SpanExporter):
            def __init__(self) -> None:
                built.append(f"trace:{transport}")

            def export(self, spans):
                return SpanExportResult.SUCCESS

        return _Fake

    def metric_exporter(transport: str) -> type:
        class _Fake(MetricExporter):
            def __init__(self) -> None:
                super().__init__()
                built.append(f"metric:{transport}")

            def export(self, metrics_data, timeout_millis=10_000, **kwargs):
                return MetricExportResult.SUCCESS

            def force_flush(self, timeout_millis=10_000):
                return True

            def shutdown(self, timeout_millis=30_000, **kwargs):
                return None

        return _Fake

    for transport in ("grpc", "http"):
        base = f"opentelemetry.exporter.otlp.proto.{transport}"
        monkeypatch.setattr(f"{base}.trace_exporter.OTLPSpanExporter", span_exporter(transport))
        monkeypatch.setattr(
            f"{base}.metric_exporter.OTLPMetricExporter", metric_exporter(transport)
        )
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda provider: None)
    monkeypatch.setattr("opentelemetry.metrics.set_meter_provider", lambda provider: None)
    yield built
    shutdown_telemetry()


class TestOtlpProtocolSelection:
    """``OTEL_EXPORTER_OTLP_*PROTOCOL`` picks each signal's exporter (#1563).

    The rules follow the OTel Python SDK: the per-signal variable wins over the
    general one, an empty value counts as unset, surrounding whitespace is
    ignored, and the default is gRPC.
    """

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            # Pins the behaviour before #1563: no protocol variable means gRPC.
            ({}, ["trace:grpc", "metric:grpc"]),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, ["trace:grpc", "metric:grpc"]),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, ["trace:http", "metric:http"]),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": " http/protobuf "}, ["trace:http", "metric:http"]),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": ""}, ["trace:grpc", "metric:grpc"]),
            (
                {"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf"},
                ["trace:http", "metric:grpc"],
            ),
            (
                {"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf"},
                ["trace:grpc", "metric:http"],
            ),
            (
                {
                    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
                },
                ["trace:grpc", "metric:http"],
            ),
            (
                {
                    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "",
                },
                ["trace:http", "metric:http"],
            ),
        ],
    )
    def test_protocol_selects_exporter(self, built_exporters, monkeypatch, env, expected):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        init_telemetry("cao")
        assert built_exporters == expected
        assert otel_module._provider is not None
        assert otel_module._meter_provider is not None

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"),
            ("OTEL_EXPORTER_OTLP_PROTOCOL", "HTTP/PROTOBUF"),
            ("OTEL_EXPORTER_OTLP_PROTOCOL", "http"),
            ("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/json"),
            ("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "http/json"),
            ("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "   "),
        ],
    )
    def test_unsupported_protocol_is_refused_and_installs_nothing(
        self, built_exporters, monkeypatch, name, value
    ):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=f"Unsupported OTLP protocol .* in {name}"):
            init_telemetry("cao")
        assert built_exporters == []
        assert otel_module._provider is None
        assert otel_module._meter_provider is None


_HTTP_PACKAGE = "opentelemetry.exporter.otlp.proto.http"


class _NotInstalled(MetaPathFinder):
    """Finds nothing for one package, as when its distribution is not installed."""

    def __init__(self, package: str) -> None:
        self.package = package

    def find_spec(self, name, path=None, target=None):
        if name == self.package:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


@contextmanager
def _http_exporter_missing(how: str):
    """Make the OTLP HTTP exporter fail to import.

    ``"package"``: the package is not installed, as on an ``[otel]`` install from
    before it joined the extra, so the import fails on the package itself.
    ``"module"``: the package is there but an exporter module fails to import.
    """
    with patch.dict(sys.modules), patch.object(sys, "meta_path", list(sys.meta_path)):
        if how == "package":
            for name in [n for n in sys.modules if n.startswith(_HTTP_PACKAGE)]:
                del sys.modules[name]
            sys.meta_path.insert(0, _NotInstalled(_HTTP_PACKAGE))
        else:
            sys.modules[f"{_HTTP_PACKAGE}.trace_exporter"] = None
            sys.modules[f"{_HTTP_PACKAGE}.metric_exporter"] = None
        yield


class TestMissingExporterPackage:
    """An older ``[otel]`` install has the SDK and the gRPC exporter but not the
    HTTP exporter. The log must name what is missing and must not claim metrics
    are on when they are not.
    """

    @pytest.mark.parametrize("how", ["package", "module"])
    def test_metrics_over_http_without_http_exporter_warns_and_reports_off(
        self, built_exporters, monkeypatch, caplog, how
    ):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "http/protobuf")
        with _http_exporter_missing(how):
            with caplog.at_level(logging.INFO, logger=otel_module.__name__):
                init_telemetry("cao")
        assert built_exporters == ["trace:grpc"]
        assert otel_module._provider is not None
        assert otel_module._meter_provider is None
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            "OTLP http/protobuf exporter (opentelemetry-exporter-otlp-proto-http) is not installed"
            in message
            for message in warnings
        ), warnings
        assert "OTel telemetry enabled (service=cao, traces=grpc, metrics=off)" in caplog.text

    @pytest.mark.parametrize("how", ["package", "module"])
    def test_traces_over_http_without_http_exporter_names_the_exporter(
        self, built_exporters, monkeypatch, caplog, how
    ):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
        with _http_exporter_missing(how):
            with caplog.at_level(logging.INFO, logger=otel_module.__name__):
                init_telemetry("cao")
        assert built_exporters == []
        assert otel_module._provider is None
        assert otel_module._meter_provider is None
        assert (
            "OTEL_SDK_DISABLED=false but the OTLP http/protobuf exporter "
            "(opentelemetry-exporter-otlp-proto-http) is not installed; telemetry stays off"
        ) in caplog.text
        assert "SDK is not installed" not in caplog.text

    def test_missing_sdk_keeps_the_sdk_message(self, built_exporters, caplog):
        with patch.dict(sys.modules, {"opentelemetry.sdk.trace": None}):
            with caplog.at_level(logging.INFO, logger=otel_module.__name__):
                init_telemetry("cao")
        assert otel_module._provider is None
        assert (
            "OTEL_SDK_DISABLED=false but the OpenTelemetry SDK is not installed; "
            "telemetry stays off"
        ) in caplog.text


class TestMetricsSetupFailure:
    def test_metrics_setup_error_warns_and_keeps_tracing(
        self, built_exporters, monkeypatch, caplog
    ):
        class _Broken:
            def __init__(self) -> None:
                raise RuntimeError("bad metrics config")

        monkeypatch.setattr(
            "opentelemetry.exporter.otlp.proto.grpc.metric_exporter.OTLPMetricExporter", _Broken
        )
        with caplog.at_level(logging.INFO, logger=otel_module.__name__):
            init_telemetry("cao")
        assert otel_module._provider is not None
        assert otel_module._meter_provider is None
        [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert record.getMessage() == "OTel metrics setup failed; tracing continues"
        assert record.exc_info is not None and "bad metrics config" in str(record.exc_info[1])
        assert "OTel telemetry enabled (service=cao, traces=grpc, metrics=off)" in caplog.text
