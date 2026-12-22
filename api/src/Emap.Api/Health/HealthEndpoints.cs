using Dapper;
using Emap.Api.Alerts;
using Emap.Api.Config;
using Emap.Api.Realtime;
using Npgsql;

namespace Emap.Api.Health;

internal sealed record ComponentHealth(string Status, string? Detail = null);

internal sealed record HealthDto(
    string Status,
    ComponentHealth Database,
    ComponentHealth Realtime,
    ComponentHealth Listener,
    ComponentHealth Worker,
    ComponentHealth Alerts,
    long? QueueDepth);

/// <summary>
/// <c>GET /health</c> only returns 503 when the API itself can't serve traffic (DB unreachable or
/// the realtime LISTEN connection has been down for over 60s). Listener, worker, and air-alert
/// issues show up as <c>degraded</c> with a 200, since we can still serve existing DB data without them.
/// </summary>
internal static class HealthEndpoints
{
    public const string HttpClientName = "health";
    private static readonly TimeSpan RealtimeGrace = TimeSpan.FromSeconds(60);
    private static readonly TimeSpan AlertsStale = TimeSpan.FromMinutes(2);

    public static void MapHealthEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapGet("/health", Check);
    }

    private static async Task<IResult> Check(
        NpgsqlDataSource db,
        ApiSettings settings,
        ListenerStatus listen,
        AlertsState alerts,
        IHttpClientFactory httpFactory,
        TimeProvider time,
        HttpContext http,
        CancellationToken ct)
    {
        var dbTask = CheckDatabaseAsync(db, ct);
        var client = httpFactory.CreateClient(HttpClientName);
        var listenerTask = CheckServiceAsync(client, settings.ListenerHealthUrl, ct);
        var workerTask = CheckServiceAsync(client, settings.WorkerHealthUrl, ct);
        await Task.WhenAll(dbTask, listenerTask, workerTask);
        var (database, queueDepth) = await dbTask;

        var downFor = listen.DownFor;
        var realtime = downFor is null
            ? new ComponentHealth("ok")
            : new ComponentHealth("down", $"LISTEN disconnected for {(int)downFor.Value.TotalSeconds} s");

        ComponentHealth alertsHealth;
        if (!alerts.Enabled)
        {
            alertsHealth = new ComponentHealth("disabled");
        }
        else if (alerts.LastSuccessAt is { } at && time.GetUtcNow() - at < AlertsStale)
        {
            alertsHealth = new ComponentHealth("ok");
        }
        else
        {
            alertsHealth = new ComponentHealth("stale", "no successful poll in the last 2 minutes");
        }

        var fatal = database.Status != "ok" || (downFor is { } d && d > RealtimeGrace);
        var components = new[] { database, realtime, await listenerTask, await workerTask, alertsHealth };
        var status = fatal ? "down" : components.All(c => c.Status is "ok" or "disabled" or "unknown") ? "ok" : "degraded";

        http.Response.Headers.CacheControl = "no-store";
        var body = new HealthDto(status, database, realtime, await listenerTask, await workerTask, alertsHealth, queueDepth);
        return Results.Json(body, statusCode: fatal ? StatusCodes.Status503ServiceUnavailable : StatusCodes.Status200OK);
    }

    private static async Task<(ComponentHealth, long?)> CheckDatabaseAsync(NpgsqlDataSource db, CancellationToken ct)
    {
        try
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(3));
            await using var conn = await db.OpenConnectionAsync(timeout.Token);
            var depth = await conn.ExecuteScalarAsync<long>(new CommandDefinition(
                "SELECT count(*) FROM raw_messages WHERE status = 'new'", cancellationToken: timeout.Token));
            return (new ComponentHealth("ok"), depth);
        }
        catch (Exception ex) when (ex is NpgsqlException or OperationCanceledException or TimeoutException)
        {
            return (new ComponentHealth("down", ex.GetType().Name), null);
        }
    }

    private static async Task<ComponentHealth> CheckServiceAsync(HttpClient client, Uri? url, CancellationToken ct)
    {
        if (url is null)
        {
            return new ComponentHealth("unknown", "health URL not configured");
        }
        try
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(2));
            using var response = await client.GetAsync(url, timeout.Token);
            return response.IsSuccessStatusCode
                ? new ComponentHealth("ok")
                : new ComponentHealth("down", $"HTTP {(int)response.StatusCode}");
        }
        catch (Exception ex) when (ex is HttpRequestException or OperationCanceledException)
        {
            return new ComponentHealth("down", ex.GetType().Name);
        }
    }

    /// <summary>
    /// Runs as <c>dotnet Emap.Api.dll healthcheck</c> for Docker. Since the chiseled image has no
    /// shell or curl, the binary probes itself and exits 0 on 200, 1 otherwise.
    /// </summary>
    public static async Task<int> RunCliAsync()
    {
        var port = Environment.GetEnvironmentVariable("ASPNETCORE_HTTP_PORTS")?.Split(';')[0] ?? "8080";
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(8) };
        try
        {
            using var response = await client.GetAsync(new Uri($"http://127.0.0.1:{port}/health"));
            return response.IsSuccessStatusCode ? 0 : 1;
        }
        catch (Exception ex) when (ex is HttpRequestException or TaskCanceledException)
        {
            return 1;
        }
    }
}
