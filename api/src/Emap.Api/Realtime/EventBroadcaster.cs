using Emap.Api.Events;
using Emap.Api.Observability;
using Microsoft.AspNetCore.SignalR;

namespace Emap.Api.Realtime;

/// <summary>
/// Tracks live-map state for both layers and pushes changed event ids out to the hub.
/// Everything is gated by a semaphore so seeds, resyncs, and notification batches don't step on each other.
/// </summary>
internal sealed partial class EventBroadcaster(
    EventQueries queries,
    IHubContext<EventsHub, IEventsClient> hub,
    ApiMetrics metrics,
    TimeProvider time,
    ILogger<EventBroadcaster> log) : IDisposable
{
    private readonly VisibleSet _state = new();
    private readonly SemaphoreSlim _gate = new(1, 1);

    /// <summary>Snapshots what's currently live. Called right after LISTEN starts so nothing slips through the gap.</summary>
    public async Task SeedAsync(CancellationToken ct)
    {
        await _gate.WaitAsync(ct);
        try
        {
            var rows = await queries.ActiveAsync(Origin.All, null, ct);
            BroadcastPlanner.Seed(_state, rows, queries.Threshold, time.GetUtcNow());
            int official = _state.Count(Origin.Official), all = _state.Count(Origin.All);
            LogSeeded(log, official, all);
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>Processes a batch of <paramref name="changed"/> event ids from Postgres notifications.</summary>
    public async Task ApplyAsync(IReadOnlySet<long> changed, CancellationToken ct)
    {
        await _gate.WaitAsync(ct);
        try
        {
            await ApplyLockedAsync(changed, changed, ct);
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>
    /// Catches up after a LISTEN drop by re-broadcasting anything changed since <paramref name="since"/>
    /// and clearing out events that expired or got deleted while we were offline.
    /// </summary>
    public async Task ResyncAsync(DateTimeOffset since, CancellationToken ct)
    {
        await _gate.WaitAsync(ct);
        try
        {
            var changed = (await queries.ChangedSinceAsync(since, ct)).ToHashSet();
            var ids = changed.Union(_state.AllIds).ToHashSet();
            var sent = await ApplyLockedAsync(ids, changed, ct);
            LogResynced(log, changed.Count, sent);
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task<int> ApplyLockedAsync(IReadOnlySet<long> ids, IReadOnlySet<long> changed, CancellationToken ct)
    {
        var rows = (await queries.ByIdsAsync(ids, ct)).ToDictionary(r => r.Id);
        var plan = BroadcastPlanner.Plan(ids, rows, _state, changed, queries.Threshold, time.GetUtcNow());
        foreach (var message in plan)
        {
            var clients = hub.Clients.Groups(message.Groups);
            var send = message.Kind switch
            {
                MessageKind.Created => clients.EventCreated(message.Event!),
                MessageKind.Updated => clients.EventUpdated(message.Event!),
                _ => clients.EventExpired(message.Expired!),
            };
            await send;
            metrics.MessageSent(message.Kind);
        }
        return plan.Count;
    }

    public void Dispose() => _gate.Dispose();

    [LoggerMessage(Level = LogLevel.Information, Message = "live map state loaded: {Official} official, {All} with community")]
    private static partial void LogSeeded(ILogger logger, int official, int all);

    [LoggerMessage(Level = LogLevel.Information, Message = "resynced after reconnect: {Changed} changed, {Sent} message(s)")]
    private static partial void LogResynced(ILogger logger, int changed, int sent);
}
