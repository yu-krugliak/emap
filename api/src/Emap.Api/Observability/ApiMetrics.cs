using System.Diagnostics.Metrics;
using Emap.Api.Alerts;
using Emap.Api.Realtime;

namespace Emap.Api.Observability;

/// <summary>
/// OTLP metrics for the API. In Prometheus, dots turn into underscores, units get appended, and
/// counters get <c>_total</c> (so <c>api.broadcast.latency</c> becomes <c>api_broadcast_latency_seconds</c>).
/// </summary>
internal sealed class ApiMetrics
{
    public const string MeterName = "Emap.Api";

    private readonly UpDownCounter<long> _hubConnections;
    private readonly Histogram<double> _broadcastLatency;
    private readonly Counter<long> _messages;
    private readonly Counter<long> _alertPollErrors;
    private readonly Counter<long> _feedback;

    public ApiMetrics(IMeterFactory factory, ListenerStatus listener, AlertsState alerts, TimeProvider time)
    {
        var meter = factory.Create(MeterName);
        _hubConnections = meter.CreateUpDownCounter<long>(
            "api.hub.connections", "{connection}", "Open realtime connections");
        _broadcastLatency = meter.CreateHistogram(
            "api.broadcast.latency",
            "s",
            "From a database notification to the hub messages being sent",
            advice: new InstrumentAdvice<double>
            {
                HistogramBucketBoundaries = [0.025, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1, 2, 5],
            });
        _messages = meter.CreateCounter<long>("api.broadcast.messages", "{message}", "Hub messages sent, by kind");
        _alertPollErrors = meter.CreateCounter<long>(
            "api.alerts.poll.errors", "{error}", "Failed polls of the air-alert upstream");
        _feedback = meter.CreateCounter<long>("api.feedback.received", "{report}", "Feedback requests, by result");

        meter.CreateObservableGauge(
            "api.events_listener.connected",
            () => listener.Connected ? 1 : 0,
            "{connection}",
            "1 while LISTEN events_changed is connected");
        meter.CreateObservableGauge(
            "api.alerts.poll.age",
            () => alerts.Enabled && alerts.LastSuccessAt is { } at
                ? [new Measurement<double>((time.GetUtcNow() - at).TotalSeconds)]
                : Array.Empty<Measurement<double>>(),
            "s",
            "Time since the last successful air-alert poll");
    }

    public void HubConnected() => _hubConnections.Add(1);

    public void HubDisconnected() => _hubConnections.Add(-1);

    public void BroadcastLatency(TimeSpan elapsed) => _broadcastLatency.Record(elapsed.TotalSeconds);

    public void MessageSent(MessageKind kind) =>
        _messages.Add(1, new KeyValuePair<string, object?>("kind", kind.ToString().ToLowerInvariant()));

    public void AlertPollFailed(string reason) =>
        _alertPollErrors.Add(1, new KeyValuePair<string, object?>("reason", reason));

    public void Feedback(string result) =>
        _feedback.Add(1, new KeyValuePair<string, object?>("result", result));
}
