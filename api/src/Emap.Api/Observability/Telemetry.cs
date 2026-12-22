using Npgsql;
using OpenTelemetry.Exporter;
using OpenTelemetry.Metrics;
using OpenTelemetry.Resources;
using OpenTelemetry.Trace;

namespace Emap.Api.Observability;

internal static class Telemetry
{
    /// <summary>
    /// Uses one JSON object per line when <c>LOG_FORMAT=json</c> (for Docker), otherwise plain
    /// single-line console logs. We never log post bodies, feedback text, client IPs, or the alerts token.
    /// </summary>
    public static WebApplicationBuilder AddEmapLogging(this WebApplicationBuilder builder)
    {
        builder.Logging.ClearProviders();
        if (string.Equals(builder.Configuration["LOG_FORMAT"], "json", StringComparison.OrdinalIgnoreCase))
        {
            builder.Logging.AddJsonConsole(o =>
            {
                o.UseUtcTimestamp = true;
                o.TimestampFormat = "yyyy-MM-ddTHH:mm:ss.fffZ";
                o.IncludeScopes = false;
            });
        }
        else
        {
            builder.Logging.AddSimpleConsole(o =>
            {
                o.SingleLine = true;
                o.UseUtcTimestamp = true;
                o.TimestampFormat = "HH:mm:ss ";
            });
        }
        if (Enum.TryParse<LogLevel>(builder.Configuration["LOG_LEVEL"], ignoreCase: true, out var level))
        {
            builder.Logging.SetMinimumLevel(level);
        }
        return builder;
    }

    /// <summary>
    /// Exports OTLP metrics (and traces if <c>OTEL_EXPORT_TRACES=true</c>) to
    /// <c>OTEL_EXPORTER_OTLP_ENDPOINT</c>, matching the Python services' env vars. Does nothing if unset.
    /// </summary>
    public static WebApplicationBuilder AddEmapTelemetry(this WebApplicationBuilder builder)
    {
        var config = builder.Configuration;
        if (string.IsNullOrWhiteSpace(config["OTEL_EXPORTER_OTLP_ENDPOINT"]))
        {
            return builder;
        }

        // Both Prometheus's OTLP receiver and Grafana Cloud expect http/protobuf rather than gRPC.
        var protocol = string.Equals(config["OTEL_EXPORTER_OTLP_PROTOCOL"], "grpc", StringComparison.OrdinalIgnoreCase)
            ? OtlpExportProtocol.Grpc
            : OtlpExportProtocol.HttpProtobuf;
        var serviceName = config["OTEL_SERVICE_NAME"] is { Length: > 0 } name ? name : "emap-api";

        var otel = builder.Services.AddOpenTelemetry()
            .ConfigureResource(r => r.AddService(serviceName))
            .WithMetrics(m => m
                .AddMeter(ApiMetrics.MeterName)
                .AddMeter("Microsoft.AspNetCore.Http.Connections")
                .AddAspNetCoreInstrumentation()
                .AddHttpClientInstrumentation()
                .AddRuntimeInstrumentation()
                .AddNpgsqlInstrumentation()
                .AddOtlpExporter(o => o.Protocol = protocol));

        if (string.Equals(config["OTEL_EXPORT_TRACES"], "true", StringComparison.OrdinalIgnoreCase))
        {
            otel.WithTracing(t => t
                .AddAspNetCoreInstrumentation()
                .AddHttpClientInstrumentation()
                .AddNpgsql()
                .AddOtlpExporter(o => o.Protocol = protocol));
        }
        return builder;
    }
}
