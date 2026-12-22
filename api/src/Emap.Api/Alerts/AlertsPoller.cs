using System.Net;
using System.Net.Http.Headers;
using Emap.Api.Config;
using Emap.Api.Observability;
using Emap.Api.Realtime;
using Microsoft.AspNetCore.SignalR;

namespace Emap.Api.Alerts;

/// <summary>
/// Polls alerts.in.ua server-side so the token never leaks to browsers (and public services are supposed to proxy anyway).
/// Hits the endpoint every 15s with <c>If-Modified-Since</c> to stay well under their 8-10 req/min soft limit,
/// then pushes any changes to all hub clients via <c>AlertChanged</c>.
/// </summary>
internal sealed partial class AlertsPoller(
    ApiSettings settings,
    AlertsState state,
    IHttpClientFactory httpFactory,
    IHubContext<EventsHub, IEventsClient> hub,
    ApiMetrics metrics,
    TimeProvider time,
    ILogger<AlertsPoller> log) : BackgroundService
{
    public const string HttpClientName = "alerts";
    public const string Path = "v1/iot/active_air_raid_alerts_by_oblast.json";
    private static readonly TimeSpan DefaultBackoff = TimeSpan.FromSeconds(60);

    private string? _lastModified;

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        if (!settings.AlertsEnabled)
        {
            LogDisabled(log);
            return;
        }

        using var timer = new PeriodicTimer(settings.AlertsPollInterval, time);
        try
        {
            do
            {
                var pause = await PollOnceAsync(stoppingToken);
                if (pause > TimeSpan.Zero)
                {
                    await Task.Delay(pause, time, stoppingToken);
                }
            }
            while (await timer.WaitForNextTickAsync(stoppingToken));
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
        {
            // App is shutting down, nothing to do.
        }
    }

    /// <summary>Runs a single poll. Returns an extra backoff delay (e.g. after a 429) or zero.</summary>
    internal async Task<TimeSpan> PollOnceAsync(CancellationToken ct)
    {
        var client = httpFactory.CreateClient(HttpClientName);
        using var request = new HttpRequestMessage(HttpMethod.Get, Path);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.AlertsToken);
        if (_lastModified is not null)
        {
            request.Headers.TryAddWithoutValidation("If-Modified-Since", _lastModified);
        }

        try
        {
            using var response = await client.SendAsync(request, ct);
            switch (response.StatusCode)
            {
                case HttpStatusCode.NotModified:
                    state.Update(null);
                    return TimeSpan.Zero;
                case HttpStatusCode.OK:
                    var body = await response.Content.ReadAsStringAsync(ct);
                    var oblasts = AlertsParser.Parse(body);
                    _lastModified = response.Content.Headers.LastModified?.ToString("R");
                    if (state.Update(oblasts))
                    {
                        await hub.Clients.All.AlertChanged(state.Snapshot());
                    }
                    return TimeSpan.Zero;
                case HttpStatusCode.TooManyRequests:
                    Fail("rate_limited");
                    return response.Headers.RetryAfter?.Delta ?? DefaultBackoff;
                case HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden:
                    Fail("unauthorized");
                    return DefaultBackoff;
                default:
                    Fail("http_" + ((int)response.StatusCode).ToString(System.Globalization.CultureInfo.InvariantCulture));
                    return TimeSpan.Zero;
            }
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            throw;
        }
        catch (OperationCanceledException)
        {
            Fail("timeout");
        }
        catch (HttpRequestException)
        {
            Fail("network");
        }
        catch (FormatException)
        {
            Fail("format");
        }
        return TimeSpan.Zero;
    }

    private void Fail(string reason)
    {
        metrics.AlertPollFailed(reason);
        LogPollFailed(log, reason);
    }

    [LoggerMessage(Level = LogLevel.Information, Message = "air-alert layer disabled: ALERTS_IN_UA_TOKEN is not set")]
    private static partial void LogDisabled(ILogger logger);

    [LoggerMessage(Level = LogLevel.Warning, Message = "air-alert poll failed: {Reason}")]
    private static partial void LogPollFailed(ILogger logger, string reason);
}

internal static class AlertsEndpoints
{
    public static void MapAlertsEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapGet("/api/alerts", (AlertsState state, HttpContext http) =>
        {
            http.Response.Headers.CacheControl = "no-store";
            return Results.Ok(state.Snapshot());
        });
    }
}
