using Emap.Api.Events;

namespace Emap.Api.Realtime;

/// <summary>
/// SignalR group naming and routing. Each client sits in one layer (official or all), always in
/// <see cref="Country"/> plus either <see cref="Ukraine"/> (whole country) or one group per
/// selected oblast. Routing ensures no client gets the same event twice: oblast events go to
/// <c>UA</c> and that oblast's group, while country-wide events (no oblast) go to <see cref="Country"/>.
/// </summary>
internal static class HubGroups
{
    public static string Layer(Origin origin) => origin == Origin.All ? "all" : "official";

    public static string Country(Origin origin) => $"country|{Layer(origin)}";

    public static string Ukraine(Origin origin) => $"UA|{Layer(origin)}";

    public static string Oblast(string code, Origin origin) => $"oblast:{code}|{Layer(origin)}";

    public static IReadOnlyList<string> Route(string? oblastCode, Origin origin) => oblastCode is null
        ? [Country(origin)]
        : [Ukraine(origin), Oblast(oblastCode, origin)];

    public static IReadOnlyList<string> ForSubscription(IReadOnlyCollection<string> oblastCodes, Origin origin)
    {
        var groups = new List<string> { Country(origin) };
        if (oblastCodes.Count == 0)
        {
            groups.Add(Ukraine(origin));
        }
        else
        {
            groups.AddRange(oblastCodes.Select(c => Oblast(c, origin)));
        }
        return groups;
    }
}

internal enum MessageKind
{
    Created,
    Updated,
    Expired,
}

internal static class ExpiredReason
{
    public const string Expired = "expired";
    public const string Deleted = "deleted";
    public const string Hidden = "hidden";
}

internal sealed record PlannedMessage(
    MessageKind Kind,
    IReadOnlyList<string> Groups,
    EventDto? Event,
    EventExpiredDto? Expired);

/// <summary>
/// Tracks which events are currently visible on each layer (event id to oblast code).
/// Lets us tell a new event apart from an update and route expiries to the right clients.
/// </summary>
internal sealed class VisibleSet
{
    private readonly Dictionary<long, string?> _official = [];
    private readonly Dictionary<long, string?> _all = [];

    public Dictionary<long, string?> For(Origin origin) => origin == Origin.All ? _all : _official;

    public IEnumerable<long> AllIds => _official.Keys.Union(_all.Keys);

    public int Count(Origin origin) => For(origin).Count;

    public void Clear()
    {
        _official.Clear();
        _all.Clear();
    }
}

internal static class BroadcastPlanner
{
    private static readonly Origin[] Layers = [Origin.Official, Origin.All];

    /// <summary>
    /// Diffs the latest rows for <paramref name="ids"/> against <paramref name="state"/> and builds
    /// the hub messages to send. A missing row means it was deleted. Only ids in <paramref name="changed"/>
    /// emit <see cref="MessageKind.Updated"/> when they stay visible; anything else (like a resync)
    /// only emits created/expired transitions.
    /// </summary>
    public static List<PlannedMessage> Plan(
        IEnumerable<long> ids,
        IReadOnlyDictionary<long, EventDto> rows,
        VisibleSet state,
        IReadOnlySet<long> changed,
        decimal threshold,
        DateTimeOffset now)
    {
        var messages = new List<PlannedMessage>();
        foreach (var id in ids.Distinct().Order())
        {
            rows.TryGetValue(id, out var row);
            foreach (var layer in Layers)
            {
                var shown = state.For(layer);
                var was = shown.TryGetValue(id, out var oldOblast);
                var visible = row is not null && Visibility.IsLiveVisible(row, layer, threshold, now);

                if (visible && !was)
                {
                    shown[id] = row!.OblastCode;
                    messages.Add(new(MessageKind.Created, HubGroups.Route(row.OblastCode, layer), row, null));
                }
                else if (visible && was)
                {
                    if (oldOblast != row!.OblastCode)
                    {
                        // Event switched oblasts, so expire it for the old oblast's clients and send the update to the new route.
                        shown[id] = row.OblastCode;
                        var oldGroups = HubGroups.Route(oldOblast, layer)
                            .Except(HubGroups.Route(row.OblastCode, layer))
                            .ToList();
                        if (oldGroups.Count > 0)
                        {
                            messages.Add(new(MessageKind.Expired, oldGroups, null,
                                new EventExpiredDto(id, now, ExpiredReason.Hidden)));
                        }
                        messages.Add(new(MessageKind.Updated, HubGroups.Route(row.OblastCode, layer), row, null));
                    }
                    else if (changed.Contains(id))
                    {
                        messages.Add(new(MessageKind.Updated, HubGroups.Route(row.OblastCode, layer), row, null));
                    }
                }
                else if (!visible && was)
                {
                    shown.Remove(id);
                    var reason = row is null
                        ? ExpiredReason.Deleted
                        : !Visibility.IsActive(row.IsExpired, row.ExpiresAt, now)
                            ? ExpiredReason.Expired
                            : ExpiredReason.Hidden;
                    var endedAt = row?.EndedAt ?? (reason == ExpiredReason.Expired ? row!.ExpiresAt : now);
                    messages.Add(new(MessageKind.Expired, HubGroups.Route(oldOblast, layer), null,
                        new EventExpiredDto(id, endedAt, reason)));
                }
            }
        }
        return messages;
    }

    /// <summary>Initializes state from whatever is currently live, without broadcasting anything.</summary>
    public static void Seed(VisibleSet state, IEnumerable<EventDto> rows, decimal threshold, DateTimeOffset now)
    {
        state.Clear();
        foreach (var row in rows)
        {
            foreach (var layer in Layers)
            {
                if (Visibility.IsLiveVisible(row, layer, threshold, now))
                {
                    state.For(layer)[row.Id] = row.OblastCode;
                }
            }
        }
    }
}
