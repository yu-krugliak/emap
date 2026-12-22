using System.Collections.Concurrent;
using Emap.Api.Alerts;
using Emap.Api.Events;
using Emap.Api.Observability;
using Emap.Api.Regions;
using Microsoft.AspNetCore.SignalR;

namespace Emap.Api.Realtime;

/// <summary>
/// Server-to-client SignalR methods (method names match the wire names). Needs to be public along
/// with its DTOs because SignalR generates the proxy class in a dynamic assembly.
/// </summary>
public interface IEventsClient
{
    Task EventCreated(EventDto e);

    Task EventUpdated(EventDto e);

    Task EventExpired(EventExpiredDto e);

    Task AlertChanged(AlertsDto alerts);
}

/// <summary>
/// Hub at <c>/hubs/events</c>. Clients only call <see cref="Subscribe"/> to pick which oblasts
/// they want (empty = whole country) and whether to include community events.
/// </summary>
internal sealed class EventsHub(SubscriptionRegistry registry, ApiMetrics metrics) : Hub<IEventsClient>
{
    public const string Path = "/hubs/events";
    private const int MaxOblasts = 27;

    public async Task Subscribe(string[]? oblastCodes, bool includeCommunity)
    {
        var codes = (oblastCodes ?? [])
            .Where(c => !string.Equals(c, RegionCodes.Country, StringComparison.Ordinal))
            .Distinct(StringComparer.Ordinal)
            .ToList();
        if (codes.Count > MaxOblasts || codes.Any(c => !RegionCodes.IsKatottg(c)))
        {
            throw new HubException("oblastCodes: KATOTTG oblast codes, at most 27");
        }

        var layer = includeCommunity ? Origin.All : Origin.Official;
        var next = HubGroups.ForSubscription(codes, layer);
        var previous = registry.Replace(Context.ConnectionId, next);

        foreach (var group in previous.Except(next))
        {
            await Groups.RemoveFromGroupAsync(Context.ConnectionId, group);
        }
        foreach (var group in next.Except(previous))
        {
            await Groups.AddToGroupAsync(Context.ConnectionId, group);
        }
    }

    public override Task OnConnectedAsync()
    {
        metrics.HubConnected();
        return base.OnConnectedAsync();
    }

    public override Task OnDisconnectedAsync(Exception? exception)
    {
        // SignalR cleans up group memberships automatically on disconnect.
        registry.Remove(Context.ConnectionId);
        metrics.HubDisconnected();
        return base.OnDisconnectedAsync(exception);
    }
}

/// <summary>Tracks each connection's active groups so we can diff and remove old ones on re-subscribe.</summary>
internal sealed class SubscriptionRegistry
{
    private readonly ConcurrentDictionary<string, IReadOnlyList<string>> _groups = new(StringComparer.Ordinal);

    public IReadOnlyList<string> Replace(string connectionId, IReadOnlyList<string> groups)
    {
        IReadOnlyList<string> previous = [];
        _groups.AddOrUpdate(
            connectionId,
            groups,
            (_, old) =>
            {
                previous = old;
                return groups;
            });
        return previous;
    }

    public void Remove(string connectionId) => _groups.TryRemove(connectionId, out _);
}
