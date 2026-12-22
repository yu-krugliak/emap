"""Wire up OTLP export for metrics, logs, and traces (Grafana Cloud / Tempo).

Does nothing if no endpoint is configured. Metrics stick to cumulative temporality (the SDK
default that Grafana Cloud's OTLP gateway wants) and export every ``METRICS_EXPORT_SECONDS``.
Traces are opt-in via ``enable_traces=True`` (``tg-worker`` turns them on for OpenRouter
``ModelGateway`` calls; ``tg-listener`` leaves them off).
"""

import logging
from collections.abc import Callable

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from emap import __version__
from emap.observability.settings import ObservabilitySettings

log = logging.getLogger(__name__)


def setup_telemetry(
    obs: ObservabilitySettings, *, enable_traces: bool = False
) -> Callable[[], None]:
    """Set up OTLP exporters and return a shutdown callback that flushes and stops them."""
    traces_url = obs.traces_endpoint if enable_traces else None
    if not obs.exporting and traces_url is None:
        log.info("telemetry export off (no OTEL_EXPORTER_OTLP_ENDPOINT)")
        return lambda: None

    headers = obs.otlp_headers()
    resource = Resource.create(
        {
            "service.name": obs.otel_service_name,
            "service.version": __version__,
            **obs.resource_attributes(),
        }
    )

    meter_provider: MeterProvider | None = None
    logger_provider: LoggerProvider | None = None
    handler: LoggingHandler | None = None
    tracer_provider: TracerProvider | None = None

    if obs.exporting:
        base = str(obs.otel_exporter_otlp_endpoint).rstrip("/")
        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{base}/v1/metrics", headers=headers, timeout=10),
            export_interval_millis=obs.metrics_export_seconds * 1000,
        )
        meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(meter_provider)

        if obs.otel_export_logs:
            logger_provider = LoggerProvider(resource=resource)
            logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(
                    OTLPLogExporter(endpoint=f"{base}/v1/logs", headers=headers, timeout=10)
                )
            )
            handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
            # Keep the exporter's own logs (export errors, urllib3 noise) off OTLP so they
            # don't loop back into itself; they still go to stderr.
            handler.addFilter(lambda r: not r.name.startswith(("opentelemetry", "urllib3")))
            logging.getLogger().addHandler(handler)

    if traces_url is not None:
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_url, headers=headers, timeout=10))
        )
        trace.set_tracer_provider(tracer_provider)

    # Never log headers (they hold the auth token); just report which signals are on.
    log.info(
        "telemetry export enabled (metrics=%s, logs=%s, traces=%s)",
        "on" if meter_provider is not None else "off",
        "on" if handler is not None else "off",
        "on" if tracer_provider is not None else "off",
    )

    def shutdown() -> None:
        if handler is not None:
            logging.getLogger().removeHandler(handler)
        if logger_provider is not None:
            logger_provider.shutdown()
        if tracer_provider is not None:
            tracer_provider.shutdown()
        if meter_provider is not None:
            meter_provider.shutdown(timeout_millis=5000)

    return shutdown
