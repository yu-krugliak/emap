using System.Text.Json;
using System.Text.RegularExpressions;

namespace Emap.Api.Events;

/// <summary>
/// Event payload returned to the map and list views. <c>Details</c> passes through the worker's
/// raw JSON (snake_case keys like <c>place_names</c>, <c>bearing_deg</c>, <c>credibility_factors</c>, etc.).
/// </summary>
public sealed record EventDto(
    long Id,
    string Category,
    string ThreatSubtype,
    string Severity,
    decimal Trust,
    bool IsOfficial,
    bool Impact,
    string? RegionCode,
    string? OblastCode,
    string GeometryKind,
    string? VectorMode,
    JsonElement? Geometry,
    JsonElement? Centroid,
    JsonElement Details,
    DateTimeOffset StartedAt,
    DateTimeOffset LastSeenAt,
    DateTimeOffset ExpiresAt,
    DateTimeOffset? EndedAt,
    bool IsExpired,
    int SourcesCount,
    DateTimeOffset UpdatedAt);

/// <summary>Event details plus the source posts that produced it (no author info included).</summary>
internal sealed record EventCardDto(EventDto Event, IReadOnlyList<EventSourceDto> Sources);

internal sealed record EventSourceDto(
    string Name,
    bool IsOfficial,
    string Role,
    DateTimeOffset PublishedAt,
    string Text,
    string? Url);

internal sealed record EventPageDto(IReadOnlyList<EventDto> Items, int Page, int PageSize, long Total);

/// <summary>Events visible at any point during [From, To], oldest first. Truncated is true if we hit the cap.</summary>
internal sealed record TimelineDto(
    DateTimeOffset From,
    DateTimeOffset To,
    IReadOnlyList<EventDto> Items,
    bool Truncated);

/// <summary>Pushed when an event drops off the live map (TTL expired, row deleted, or hidden).</summary>
public sealed record EventExpiredDto(long Id, DateTimeOffset EndedAt, string Reason);

/// <summary>Dapper projection for <see cref="EventQueries"/> (underscore-matched columns).</summary>
internal sealed class EventRow
{
    public long Id { get; init; }
    public string Category { get; init; } = "";
    public string ThreatSubtype { get; init; } = "";
    public string Severity { get; init; } = "";
    public decimal Trust { get; init; }
    public bool Impact { get; init; }
    public string? RegionCode { get; init; }
    public string? OblastCode { get; init; }
    public string GeometryKind { get; init; } = "";
    public string? VectorMode { get; init; }
    public string? GeometryJson { get; init; }
    public string? CentroidJson { get; init; }
    public string? DetailsJson { get; init; }
    public DateTime StartedAt { get; init; }
    public DateTime LastSeenAt { get; init; }
    public DateTime ExpiresAt { get; init; }
    public DateTime? EndedAt { get; init; }
    public bool IsExpired { get; init; }
    public long SourcesCount { get; init; }
    public DateTime UpdatedAt { get; init; }

    public EventDto ToDto() => new(
        Id,
        Category,
        ThreatSubtype,
        Severity,
        Trust,
        IsOfficial: Trust >= Visibility.OfficialTrust,
        Impact,
        RegionCode,
        OblastCode,
        GeometryKind,
        VectorMode,
        ParseJson(GeometryJson),
        ParseJson(CentroidJson),
        ParseJson(DetailsJson) ?? EmptyObject,
        Utc(StartedAt),
        Utc(LastSeenAt),
        Utc(ExpiresAt),
        // The expirer sets ended_at, but if a row is already past its TTL before the sweep runs, fall back to ExpiresAt.
        EndedAt is { } ended ? Utc(ended) : IsExpired ? Utc(ExpiresAt) : null,
        IsExpired,
        (int)SourcesCount,
        Utc(UpdatedAt));

    private static readonly JsonElement EmptyObject = JsonDocument.Parse("{}").RootElement.Clone();

    private static JsonElement? ParseJson(string? json)
    {
        if (string.IsNullOrEmpty(json))
        {
            return null;
        }
        using var doc = JsonDocument.Parse(json);
        return doc.RootElement.Clone();
    }

    internal static DateTimeOffset Utc(DateTime value) =>
        new(DateTime.SpecifyKind(value, DateTimeKind.Utc), TimeSpan.Zero);
}

internal sealed class EventSourceRow
{
    public string SourceName { get; init; } = "";
    public string? TgUsername { get; init; }
    public bool IsOfficial { get; init; }
    public string Role { get; init; } = "";
    public long ExternalId { get; init; }
    public DateTime PublishedAt { get; init; }
    public string Text { get; init; } = "";

    public EventSourceDto ToDto() => new(
        SourceName,
        IsOfficial,
        Role,
        EventRow.Utc(PublishedAt),
        Text,
        TelegramLinks.PostUrl(TgUsername, ExternalId));
}

internal static partial class TelegramLinks
{
    /// <summary>
    /// Builds <c>https://t.me/&lt;username&gt;/&lt;id&gt;</c>, or returns null if the channel has no
    /// public username (private channels don't have shareable links).
    /// </summary>
    public static string? PostUrl(string? username, long externalId)
    {
        if (string.IsNullOrWhiteSpace(username) || externalId <= 0)
        {
            return null;
        }
        var name = username.Trim().TrimStart('@');
        return UsernamePattern().IsMatch(name) ? $"https://t.me/{name}/{externalId}" : null;
    }

    [GeneratedRegex("^[A-Za-z][A-Za-z0-9_]{3,31}$")]
    private static partial Regex UsernamePattern();
}
