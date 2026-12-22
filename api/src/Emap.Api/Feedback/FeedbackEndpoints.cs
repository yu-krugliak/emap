using System.Globalization;
using System.Threading.RateLimiting;
using Dapper;
using Emap.Api.Config;
using Emap.Api.Observability;
using Microsoft.AspNetCore.RateLimiting;
using Npgsql;

namespace Emap.Api.Feedback;

internal sealed record FeedbackRequest(string? Type, string? Description, long? EventId);

internal sealed record FeedbackCreatedDto(long Id, DateTimeOffset CreatedAt);

internal static class FeedbackValidator
{
    public const int MinLength = 10;
    public const int MaxLength = 2000;

    public static readonly IReadOnlySet<string> Types =
        new HashSet<string>(StringComparer.Ordinal) { "geo_error", "wrong_category", "new_source", "other" };

    /// <summary>Maps field names to validation messages (empty if valid). Never echoes user input.</summary>
    public static Dictionary<string, string[]> Validate(FeedbackRequest? request)
    {
        var errors = new Dictionary<string, string[]>();
        if (request is null)
        {
            errors["body"] = ["a JSON object is required"];
            return errors;
        }
        if (request.Type is null || !Types.Contains(request.Type))
        {
            errors["type"] = ["one of: " + string.Join(", ", Types)];
        }
        var length = request.Description?.Trim().Length ?? 0;
        if (length is < MinLength or > MaxLength)
        {
            errors["description"] = [$"{MinLength} to {MaxLength} characters"];
        }
        if (request.EventId is <= 0)
        {
            errors["eventId"] = ["a positive event id"];
        }
        return errors;
    }
}

internal static class FeedbackEndpoints
{
    public const string RateLimitPolicy = "feedback";

    /// <summary>
    /// Fixed-window rate limit per client IP (from nginx's X-Forwarded-For). Kept only in memory
    /// as the partition key, never logged or saved to the DB.
    /// </summary>
    public static IServiceCollection AddFeedbackRateLimit(this IServiceCollection services)
    {
        services.AddRateLimiter(options =>
        {
            options.RejectionStatusCode = StatusCodes.Status429TooManyRequests;
            options.AddPolicy(RateLimitPolicy, http =>
            {
                var settings = http.RequestServices.GetRequiredService<ApiSettings>();
                return RateLimitPartition.GetFixedWindowLimiter(
                    http.Connection.RemoteIpAddress?.ToString() ?? "unknown",
                    _ => new FixedWindowRateLimiterOptions
                    {
                        PermitLimit = settings.FeedbackPermitLimit,
                        Window = settings.FeedbackWindow,
                        QueueLimit = 0,
                    });
            });
            options.OnRejected = async (context, ct) =>
            {
                var settings = context.HttpContext.RequestServices.GetRequiredService<ApiSettings>();
                var retryAfter = context.Lease.TryGetMetadata(MetadataName.RetryAfter, out var after)
                    ? after
                    : settings.FeedbackWindow;
                var seconds = Math.Max(1, (int)Math.Ceiling(retryAfter.TotalSeconds));
                context.HttpContext.Response.Headers.RetryAfter = seconds.ToString(CultureInfo.InvariantCulture);
                context.HttpContext.RequestServices.GetRequiredService<ApiMetrics>().Feedback("rate_limited");
                await Results.Problem(
                        title: "Too many reports",
                        detail: "Try again later.",
                        statusCode: StatusCodes.Status429TooManyRequests,
                        extensions: new Dictionary<string, object?> { ["retryAfterSeconds"] = seconds })
                    .ExecuteAsync(context.HttpContext);
            };
        });
        return services;
    }

    public static void MapFeedbackEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapPost("/api/feedback", Create).RequireRateLimiting(RateLimitPolicy);
    }

    private static async Task<IResult> Create(
        FeedbackRequest? request, NpgsqlDataSource db, ApiMetrics metrics, CancellationToken ct)
    {
        var errors = FeedbackValidator.Validate(request);
        if (errors.Count > 0)
        {
            metrics.Feedback("invalid");
            return Results.ValidationProblem(errors);
        }

        const string sql = """
            INSERT INTO feedback (type, description, event_id)
            VALUES (@type, @description, @eventId)
            RETURNING id, created_at
            """;
        try
        {
            await using var conn = await db.OpenConnectionAsync(ct);
            var row = await conn.QuerySingleAsync<(long Id, DateTime CreatedAt)>(new CommandDefinition(
                sql,
                new { type = request!.Type, description = request.Description!.Trim(), eventId = request.EventId },
                cancellationToken: ct));
            metrics.Feedback("created");
            return Results.Created(
                (string?)null,
                new FeedbackCreatedDto(row.Id, Events.EventRow.Utc(row.CreatedAt)));
        }
        catch (PostgresException ex) when (ex.SqlState == PostgresErrorCodes.ForeignKeyViolation)
        {
            metrics.Feedback("invalid");
            return Results.ValidationProblem(
                new Dictionary<string, string[]> { ["eventId"] = ["no such event"] });
        }
    }
}
