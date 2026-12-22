using System.Text.Json;
using System.Threading.Channels;
using Emap.Api.Config;
using Emap.Api.Observability;
using Npgsql;

namespace Emap.Api.Realtime;

/// <summary>
/// Buffers incoming event ids over a short window so a bulk update (like the expirer sweeping
/// hundreds of rows at once) turns into one DB query and broadcast round instead of hundreds.
/// If a batch fails, we keep its ids and retry them together with any new ones that arrived.
/// </summary>
internal sealed partial class NotificationBatcher(TimeSpan window, TimeProvider time)
{
    private static readonly TimeSpan RetryDelay = TimeSpan.FromSeconds(1);

    private readonly Channel<(long Id, long Timestamp)> _channel =
        Channel.CreateUnbounded<(long, long)>(new UnboundedChannelOptions { SingleReader = true });

    public void Post(long id) => _channel.Writer.TryWrite((id, time.GetTimestamp()));

    public void Complete() => _channel.Writer.TryComplete();

    /// <param name="handler">Runs for each batch; throw to keep the ids and retry.</param>
    /// <param name="onBatchDone">Called with elapsed time from the first notification in the batch until the handler finishes.</param>
    public async Task RunAsync(
        Func<IReadOnlySet<long>, CancellationToken, Task> handler,
        Action<TimeSpan> onBatchDone,
        ILogger log,
        CancellationToken ct)
    {
        var reader = _channel.Reader;
        var pending = new HashSet<long>();
        long firstTimestamp = 0;
        while (!ct.IsCancellationRequested)
        {
            if (pending.Count == 0)
            {
                if (!await reader.WaitToReadAsync(ct))
                {
                    return;
                }
                if (reader.TryRead(out var first))
                {
                    pending.Add(first.Id);
                    firstTimestamp = first.Timestamp;
                }
            }

            await Task.Delay(window, time, ct);
            while (reader.TryRead(out var next))
            {
                pending.Add(next.Id);
            }

            try
            {
                await handler(pending, ct);
                onBatchDone(time.GetElapsedTime(firstTimestamp));
                pending = [];
            }
            catch (Exception ex) when (ex is not OperationCanceledException || !ct.IsCancellationRequested)
            {
                LogBatchFailed(log, pending.Count, ex.GetType().Name);
                await Task.Delay(RetryDelay, time, ct);
            }
        }
    }

    [LoggerMessage(Level = LogLevel.Warning, Message = "event batch of {Count} failed ({Error}); retrying")]
    private static partial void LogBatchFailed(ILogger logger, int count, string error);
}

/// <summary>Tracks whether the Postgres LISTEN connection is up, used by /health and metrics.</summary>
internal sealed class ListenerStatus(TimeProvider time)
{
    private readonly Lock _lock = new();
    private bool _connected;
    private DateTimeOffset _since = time.GetUtcNow();

    public bool Connected
    {
        get
        {
            lock (_lock)
            {
                return _connected;
            }
        }
    }

    /// <summary>Duration since the connection dropped, or null if it's currently up.</summary>
    public TimeSpan? DownFor
    {
        get
        {
            lock (_lock)
            {
                return _connected ? null : time.GetUtcNow() - _since;
            }
        }
    }

    public void Set(bool connected)
    {
        lock (_lock)
        {
            if (connected != _connected)
            {
                _connected = connected;
                _since = time.GetUtcNow();
            }
        }
    }
}

/// <summary>
/// Holds a dedicated Postgres connection for <c>LISTEN events_changed</c> (trigger payloads look
/// like <c>{op, event_id, trust, is_expired}</c>) and feeds ids to the broadcaster in batches.
/// Reconnects with 1-15s backoff and resyncs any changes missed while disconnected.
/// </summary>
internal sealed partial class EventsNotificationListener(
    ApiSettings settings,
    EventBroadcaster broadcaster,
    ListenerStatus status,
    ApiMetrics metrics,
    TimeProvider time,
    ILogger<EventsNotificationListener> log) : BackgroundService
{
    public const string Channel = "events_changed";
    public static readonly TimeSpan BatchWindow = TimeSpan.FromMilliseconds(100);
    private static readonly TimeSpan KeepAlive = TimeSpan.FromSeconds(30);
    private static readonly TimeSpan MaxBackoff = TimeSpan.FromSeconds(15);
    // Pad the resync lookback window to cover clock skew and in-flight transactions.
    private static readonly TimeSpan ResyncMargin = TimeSpan.FromSeconds(10);

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        var batcher = new NotificationBatcher(BatchWindow, time);
        var processing = Task.Run(
            () => batcher.RunAsync(broadcaster.ApplyAsync, metrics.BroadcastLatency, log, stoppingToken),
            stoppingToken);
        try
        {
            await ListenAsync(batcher, stoppingToken);
        }
        finally
        {
            batcher.Complete();
            try
            {
                await processing;
            }
            catch (OperationCanceledException)
            {
                // Normal shutdown.
            }
        }
    }

    private async Task ListenAsync(NotificationBatcher batcher, CancellationToken ct)
    {
        var connectionString = new NpgsqlConnectionStringBuilder(settings.ConnectionString)
        {
            Pooling = false,
            KeepAlive = 30,
            ApplicationName = "emap-api-listen",
        }.ConnectionString;

        var backoff = TimeSpan.FromSeconds(1);
        var seeded = false;
        var lastAlive = time.GetUtcNow();

        while (!ct.IsCancellationRequested)
        {
            try
            {
                await using var conn = new NpgsqlConnection(connectionString);
                await conn.OpenAsync(ct);
                conn.Notification += (_, e) =>
                {
                    if (TryParseEventId(e.Payload, out var id))
                    {
                        batcher.Post(id);
                    }
                };
                await using (var listen = new NpgsqlCommand($"LISTEN {Channel}", conn))
                {
                    await listen.ExecuteNonQueryAsync(ct);
                }

                // Start LISTEN before reading initial state so we don't miss anything in between.
                if (!seeded)
                {
                    await broadcaster.SeedAsync(ct);
                    seeded = true;
                }
                else
                {
                    await broadcaster.ResyncAsync(lastAlive - ResyncMargin, ct);
                }
                status.Set(true);
                backoff = TimeSpan.FromSeconds(1);
                LogListening(log);

                while (!ct.IsCancellationRequested)
                {
                    lastAlive = time.GetUtcNow();
                    if (!await conn.WaitAsync(KeepAlive, ct))
                    {
                        await using var ping = new NpgsqlCommand("SELECT 1", conn);
                        await ping.ExecuteScalarAsync(ct);
                    }
                }
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested)
            {
                break;
            }
            catch (Exception ex)
            {
                status.Set(false);
                LogDisconnected(log, ex.GetType().Name, backoff.TotalSeconds);
                try
                {
                    await Task.Delay(backoff, time, ct);
                }
                catch (OperationCanceledException)
                {
                    break;
                }
                backoff = TimeSpan.FromTicks(Math.Min(backoff.Ticks * 2, MaxBackoff.Ticks));
            }
        }
        status.Set(false);
    }

    internal static bool TryParseEventId(string? payload, out long id)
    {
        id = 0;
        if (string.IsNullOrEmpty(payload))
        {
            return false;
        }
        try
        {
            using var doc = JsonDocument.Parse(payload);
            return doc.RootElement.ValueKind == JsonValueKind.Object
                && doc.RootElement.TryGetProperty("event_id", out var value)
                && value.TryGetInt64(out id);
        }
        catch (JsonException)
        {
            return false;
        }
    }

    [LoggerMessage(Level = LogLevel.Information, Message = "LISTEN events_changed connected")]
    private static partial void LogListening(ILogger logger);

    [LoggerMessage(Level = LogLevel.Warning, Message = "LISTEN events_changed lost ({Error}); retrying in {Seconds} s")]
    private static partial void LogDisconnected(ILogger logger, string error, double seconds);
}
