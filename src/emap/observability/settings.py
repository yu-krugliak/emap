"""Observability settings loaded from env vars and `.env`.

The OpenTelemetry SDK only looks at ``os.environ`` (not `.env`), so we load the OTLP
endpoint and headers here and pass them in directly. If no endpoint is set, nothing gets
exported (handy for tests and offline dev). Headers contain the Grafana Cloud token, so we
keep them in a `SecretStr` and only print field names on validation errors.
"""

from typing import Literal
from urllib.parse import unquote

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ObservabilitySettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Use text locally, json in Docker.
    log_format: Literal["text", "json"] = "text"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # GET /health server (set port to 0 to disable). Binds to 127.0.0.1 because Docker's
    # healthcheck runs inside the container anyway.
    health_host: str = "127.0.0.1"
    health_port: int = Field(default=8081, ge=0, le=65535)
    # Push interval for metrics.
    metrics_export_seconds: float = Field(default=30, gt=0)
    # Grafana Cloud OTLP gateway URL, e.g. https://otlp-gateway-prod-eu-west-2.grafana.net/otlp
    otel_exporter_otlp_endpoint: str | None = None
    # "Authorization=Basic%20<base64 of instance-id:token>" (URL-encoded values, OTel format)
    otel_exporter_otlp_headers: SecretStr | None = None
    otel_service_name: str = "tg-listener"
    # e.g. "deployment.environment=dev"
    otel_resource_attributes: str | None = None
    # OTLP log export relies on the SDK's private _logs module, so allow toggling it off.
    otel_export_logs: bool = True
    # OTLP trace export (used by tg-worker for OpenRouter ModelGateway spans).
    # Turn this off if you're only running self-hosted Prometheus without Tempo/Grafana Cloud.
    otel_export_traces: bool = True
    # Optional override URL for OTLP/HTTP traces (defaults to
    # <otel_exporter_otlp_endpoint>/v1/traces).
    otel_exporter_otlp_traces_endpoint: str | None = None

    @property
    def exporting(self) -> bool:
        return bool(self.otel_exporter_otlp_endpoint)

    @property
    def traces_endpoint(self) -> str | None:
        if not self.otel_export_traces:
            return None
        if self.otel_exporter_otlp_traces_endpoint:
            return self.otel_exporter_otlp_traces_endpoint.rstrip("/")
        if self.otel_exporter_otlp_endpoint:
            return f"{self.otel_exporter_otlp_endpoint.rstrip('/')}/v1/traces"
        return None

    def otlp_headers(self) -> dict[str, str]:
        if self.otel_exporter_otlp_headers is None:
            return {}
        return _pairs(self.otel_exporter_otlp_headers.get_secret_value())

    def resource_attributes(self) -> dict[str, str]:
        return _pairs(self.otel_resource_attributes or "")


def _pairs(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in value.split(","):
        key, sep, val = part.partition("=")
        if sep and key.strip():
            out[unquote(key.strip())] = unquote(val.strip())
    return out
