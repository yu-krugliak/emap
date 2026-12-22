namespace Emap.Api.Events;

/// <summary>Which source layer the client wants: official only, or official + community.</summary>
internal enum Origin
{
    Official,
    All,
}

/// <summary>
/// Single source of truth for whether an event is visible. Both HTTP endpoints and the SignalR hub
/// go through this so low-trust community events can't slip through anywhere.
/// </summary>
internal static class Visibility
{
    /// <summary>Trust 1.000 is only for officially confirmed events.</summary>
    public const decimal OfficialTrust = 1.000m;

    /// <summary>
    /// Air alerts and tactical aviation warnings live on the air-alert layer, not the events layer.
    /// </summary>
    public const string LayerSql = "e.category <> 'air_alert' AND e.threat_subtype <> 'aviation'";

    /// <summary>Still live: not marked expired by the sweeper and hasn't passed its TTL yet.</summary>
    public const string ActiveSql = "e.is_expired = false AND e.expires_at > now()";

    public static bool TryParseOrigin(string? value, out Origin origin)
    {
        switch (value?.Trim().ToLowerInvariant())
        {
            case null or "" or "official":
                origin = Origin.Official;
                return true;
            case "all":
                origin = Origin.All;
                return true;
            default:
                origin = Origin.Official;
                return false;
        }
    }

    /// <summary>SQL filter for table alias <c>e</c>; uses <c>@threshold</c> when <see cref="Origin.All"/> is requested.</summary>
    public static string TrustSql(Origin origin) => origin == Origin.Official
        ? "e.trust = 1.000"
        : "(e.trust = 1.000 OR e.trust >= @threshold)";

    public static bool IsOnEventLayer(string category, string threatSubtype) =>
        category != "air_alert" && threatSubtype != "aviation";

    public static bool PassesTrust(decimal trust, Origin origin, decimal threshold) =>
        trust >= OfficialTrust || (origin == Origin.All && trust >= threshold);

    public static bool IsActive(bool isExpired, DateTimeOffset expiresAt, DateTimeOffset now) =>
        !isExpired && expiresAt > now;

    /// <summary>Returns true if a client subscribed to <paramref name="origin"/> should see this event live.</summary>
    public static bool IsLiveVisible(EventDto e, Origin origin, decimal threshold, DateTimeOffset now) =>
        IsOnEventLayer(e.Category, e.ThreatSubtype)
        && IsActive(e.IsExpired, e.ExpiresAt, now)
        && PassesTrust(e.Trust, origin, threshold);
}
