using System.Globalization;
using System.Text.RegularExpressions;
using Emap.Api.Config;

namespace Emap.Api.Events;

internal static partial class EventsEndpoints
{
    public static void MapEventsEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapGet("/api/events", ListActive);
        app.MapGet("/api/events/{id:long}", GetCard);
        app.MapGet("/api/regions/{code}/events", RegionLog);
        app.MapGet("/api/regions/{code}/timeline", RegionTimeline);
    }

    private static async Task<IResult> ListActive(
        string? origin, string? category, EventQueries queries, WorkerConfig config, CancellationToken ct)
    {
        var errors = new Dictionary<string, string[]>();
        var parsedOrigin = ParseOrigin(origin, errors);
        var categories = ParseCategories(category, config, errors);
        if (errors.Count > 0)
        {
            return Results.ValidationProblem(errors);
        }
        return Results.Ok(await queries.ActiveAsync(parsedOrigin, categories, ct));
    }

    private static async Task<IResult> GetCard(long id, string? origin, EventQueries queries, CancellationToken ct)
    {
        var errors = new Dictionary<string, string[]>();
        var parsedOrigin = ParseOrigin(origin, errors);
        if (errors.Count > 0)
        {
            return Results.ValidationProblem(errors);
        }
        var card = await queries.CardAsync(id, parsedOrigin, ct);
        return card is null ? Results.NotFound() : Results.Ok(card);
    }

    private static async Task<IResult> RegionLog(
        string code,
        string? origin,
        string? category,
        string? status,
        string? from,
        string? to,
        string? page,
        EventQueries queries,
        WorkerConfig config,
        CancellationToken ct)
    {
        var errors = new Dictionary<string, string[]>();
        var parsedOrigin = ParseOrigin(origin, errors);
        var categories = ParseCategories(category, config, errors);

        var oblast = ParseRegion(code, errors);

        var statusFilter = status?.Trim().ToLowerInvariant() switch
        {
            null or "" or "any" => EventStatusFilter.Any,
            "active" => EventStatusFilter.Active,
            "expired" or "ended" => EventStatusFilter.Ended,
            _ => (EventStatusFilter?)null,
        };
        if (statusFilter is null)
        {
            errors["status"] = ["active, expired or any"];
        }

        var fromTs = ParseTimestamp(from, "from", errors);
        var toTs = ParseTimestamp(to, "to", errors);
        if (fromTs is not null && toTs is not null && fromTs > toTs)
        {
            errors["from"] = ["must not be after 'to'"];
        }

        var pageNo = 1;
        if (!string.IsNullOrEmpty(page)
            && (!int.TryParse(page, CultureInfo.InvariantCulture, out pageNo) || pageNo < 1 || pageNo > 10_000))
        {
            errors["page"] = ["a number from 1"];
        }

        if (errors.Count > 0)
        {
            return Results.ValidationProblem(errors);
        }
        var query = new EventLogQuery(parsedOrigin, oblast, categories, statusFilter!.Value, fromTs, toTs, pageNo);
        return Results.Ok(await queries.LogAsync(query, ct));
    }

    /// <summary>
    /// Returns every event that was active at any point in [from, to] so the frontend timeline
    /// can scrub and replay the map over that window.
    /// </summary>
    private static async Task<IResult> RegionTimeline(
        string code,
        string? origin,
        string? category,
        string? from,
        string? to,
        EventQueries queries,
        WorkerConfig config,
        CancellationToken ct)
    {
        var errors = new Dictionary<string, string[]>();
        var parsedOrigin = ParseOrigin(origin, errors);
        var categories = ParseCategories(category, config, errors);
        var oblast = ParseRegion(code, errors);
        var fromTs = ParseTimestamp(from, "from", errors);
        var toTs = ParseTimestamp(to, "to", errors);
        if (string.IsNullOrWhiteSpace(from))
        {
            errors["from"] = ["required, an ISO 8601 timestamp"];
        }
        if (string.IsNullOrWhiteSpace(to))
        {
            errors["to"] = ["required, an ISO 8601 timestamp"];
        }
        if (fromTs is { } f && toTs is { } t && f >= t)
        {
            errors["from"] = ["must be before 'to'"];
        }

        if (errors.Count > 0)
        {
            return Results.ValidationProblem(errors);
        }
        var query = new TimelineQuery(parsedOrigin, oblast, categories, fromTs!.Value, toTs!.Value);
        return Results.Ok(await queries.TimelineAsync(query, ct));
    }

    /// <summary>Treats UA as the whole country (returns null); anything else has to be an oblast KATOTTG code.</summary>
    private static string? ParseRegion(string code, Dictionary<string, string[]> errors)
    {
        if (string.Equals(code, Regions.RegionCodes.Country, StringComparison.Ordinal))
        {
            return null;
        }
        if (!Regions.RegionCodes.IsKatottg(code))
        {
            errors["code"] = ["an oblast KATOTTG code (UA + 17 digits) or UA"];
        }
        return code;
    }

    private static Origin ParseOrigin(string? value, Dictionary<string, string[]> errors)
    {
        if (!Visibility.TryParseOrigin(value, out var origin))
        {
            errors["origin"] = ["official or all"];
        }
        return origin;
    }

    internal static IReadOnlyList<string>? ParseCategories(
        string? value, WorkerConfig config, Dictionary<string, string[]> errors)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        var codes = value.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Distinct(StringComparer.Ordinal)
            .ToList();
        var unknown = codes.Where(c => !config.IsEventCategory(c)).ToList();
        if (unknown.Count > 0)
        {
            errors["category"] = ["unknown category: " + string.Join(", ", unknown.Select(Sanitize))];
        }
        return codes;
    }

    private static DateTimeOffset? ParseTimestamp(string? value, string field, Dictionary<string, string[]> errors)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        if (DateTimeOffset.TryParse(
                value, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
                out var ts))
        {
            return ts;
        }
        errors[field] = ["an ISO 8601 timestamp"];
        return null;
    }

    // Only echo back short identifier-like strings so we don't reflect arbitrary user input.
    private static string Sanitize(string value) =>
        IdentifierPattern().IsMatch(value) ? value : "(invalid)";

    [GeneratedRegex("^[a-z_]{1,32}$")]
    private static partial Regex IdentifierPattern();
}
