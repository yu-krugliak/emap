using System.Text;
using Dapper;
using Emap.Api.Config;
using Npgsql;

namespace Emap.Api.Events;

internal sealed record EventLogQuery(
    Origin Origin,
    string? OblastCode,
    IReadOnlyList<string>? Categories,
    EventStatusFilter Status,
    DateTimeOffset? From,
    DateTimeOffset? To,
    int Page);

internal sealed record TimelineQuery(
    Origin Origin,
    string? OblastCode,
    IReadOnlyList<string>? Categories,
    DateTimeOffset From,
    DateTimeOffset To);

internal enum EventStatusFilter
{
    Any,
    Active,
    Ended,
}

/// <summary>Raw SQL queries against <c>events</c>; Postgres handles the GeoJSON conversion.</summary>
internal sealed class EventQueries(NpgsqlDataSource db, WorkerConfig workerConfig)
{
    public const int PageSize = 50;

    /// <summary>Max events returned in a single timeline response before we mark it truncated.</summary>
    public const int TimelineLimit = 5000;

    private const string SelectColumns = """
        SELECT
            e.id,
            e.category,
            e.threat_subtype,
            e.severity,
            e.trust,
            e.impact,
            e.region_katottg_code AS region_code,
            e.oblast_code,
            e.geometry_kind,
            e.vector_mode,
            ST_AsGeoJSON(e.geometry, 5) AS geometry_json,
            ST_AsGeoJSON(e.centroid, 5) AS centroid_json,
            e.details::text AS details_json,
            e.started_at,
            e.last_seen_at,
            e.expires_at,
            e.ended_at,
            e.is_expired,
            e.updated_at,
            (
                SELECT count(DISTINCT rm.source_id)
                FROM event_messages em
                JOIN raw_messages rm ON rm.id = em.raw_message_id
                WHERE em.event_id = e.id
            ) AS sources_count
        FROM events e
        """;

    private const string SourcesSql = """
        SELECT DISTINCT ON (rm.id)
            s.name AS source_name,
            s.tg_username,
            s.is_official,
            em.role,
            rm.external_id,
            rm.published_at,
            rm.text
        FROM event_messages em
        JOIN raw_messages rm ON rm.id = em.raw_message_id
        JOIN sources s ON s.id = rm.source_id
        WHERE em.event_id = @id
        ORDER BY rm.id, em.feature_index
        """;

    public decimal Threshold => workerConfig.DisplayThreshold;

    /// <summary>Active events for the live map on the given layer, newest first.</summary>
    public async Task<IReadOnlyList<EventDto>> ActiveAsync(
        Origin origin, IReadOnlyList<string>? categories, CancellationToken ct)
    {
        var sql = new StringBuilder(SelectColumns)
            .Append(" WHERE ").Append(Visibility.LayerSql)
            .Append(" AND ").Append(Visibility.ActiveSql)
            .Append(" AND ").Append(Visibility.TrustSql(origin));
        var args = new DynamicParameters(new { threshold = Threshold });
        if (categories is { Count: > 0 })
        {
            sql.Append(" AND e.category = ANY(@categories)");
            args.Add("categories", categories.ToArray());
        }
        sql.Append(" ORDER BY e.started_at DESC, e.id DESC");

        await using var conn = await db.OpenConnectionAsync(ct);
        var rows = await conn.QueryAsync<EventRow>(new CommandDefinition(sql.ToString(), args, cancellationToken: ct));
        return rows.Select(r => r.ToDto()).ToList();
    }

    /// <summary>Fetches an event card (active or ended) if it passes layer and trust checks.</summary>
    public async Task<EventCardDto?> CardAsync(long id, Origin origin, CancellationToken ct)
    {
        var sql = $"{SelectColumns} WHERE e.id = @id AND {Visibility.LayerSql} AND {Visibility.TrustSql(origin)}";
        await using var conn = await db.OpenConnectionAsync(ct);
        var row = await conn.QuerySingleOrDefaultAsync<EventRow>(
            new CommandDefinition(sql, new { id, threshold = Threshold }, cancellationToken: ct));
        if (row is null)
        {
            return null;
        }
        var sources = await conn.QueryAsync<EventSourceRow>(
            new CommandDefinition(SourcesSql, new { id }, cancellationToken: ct));
        var ordered = sources
            .OrderBy(s => s.PublishedAt)
            .Select(s => s.ToDto())
            .ToList();
        return new EventCardDto(row.ToDto(), ordered);
    }

    /// <summary>Paginated event log / archive, filtered and sorted newest first.</summary>
    public async Task<EventPageDto> LogAsync(EventLogQuery q, CancellationToken ct)
    {
        var where = new StringBuilder(" WHERE ").Append(Visibility.LayerSql)
            .Append(" AND ").Append(Visibility.TrustSql(q.Origin));
        var args = new DynamicParameters(new { threshold = Threshold });
        if (q.OblastCode is not null)
        {
            where.Append(" AND e.oblast_code = @oblast");
            args.Add("oblast", q.OblastCode);
        }
        if (q.Categories is { Count: > 0 })
        {
            where.Append(" AND e.category = ANY(@categories)");
            args.Add("categories", q.Categories.ToArray());
        }
        switch (q.Status)
        {
            case EventStatusFilter.Active:
                where.Append(" AND ").Append(Visibility.ActiveSql);
                break;
            case EventStatusFilter.Ended:
                where.Append(" AND NOT (").Append(Visibility.ActiveSql).Append(')');
                break;
            case EventStatusFilter.Any:
                break;
        }
        if (q.From is { } from)
        {
            where.Append(" AND e.started_at >= @from");
            args.Add("from", from.UtcDateTime);
        }
        if (q.To is { } to)
        {
            where.Append(" AND e.started_at <= @to");
            args.Add("to", to.UtcDateTime);
        }
        args.Add("limit", PageSize);
        args.Add("offset", (q.Page - 1) * PageSize);

        var whereSql = where.ToString();
        var listSql = $"{SelectColumns}{whereSql} ORDER BY e.started_at DESC, e.id DESC LIMIT @limit OFFSET @offset";
        var countSql = $"SELECT count(*) FROM events e{whereSql}";

        await using var conn = await db.OpenConnectionAsync(ct);
        var total = await conn.ExecuteScalarAsync<long>(new CommandDefinition(countSql, args, cancellationToken: ct));
        var rows = await conn.QueryAsync<EventRow>(new CommandDefinition(listSql, args, cancellationToken: ct));
        return new EventPageDto(rows.Select(r => r.ToDto()).ToList(), q.Page, PageSize, total);
    }

    /// <summary>
    /// Returns events overlapping [from, to], oldest first (started by <c>to</c> and still active
    /// or not past TTL at <c>from</c>). Capped at <see cref="TimelineLimit"/> rows.
    /// </summary>
    public async Task<TimelineDto> TimelineAsync(TimelineQuery q, CancellationToken ct)
    {
        var sql = new StringBuilder(SelectColumns)
            .Append(" WHERE ").Append(Visibility.LayerSql)
            .Append(" AND ").Append(Visibility.TrustSql(q.Origin))
            .Append(" AND e.started_at <= @to AND COALESCE(e.ended_at, e.expires_at) >= @from");
        var args = new DynamicParameters(new
        {
            threshold = Threshold,
            from = q.From.UtcDateTime,
            to = q.To.UtcDateTime,
            limit = TimelineLimit + 1,
        });
        if (q.OblastCode is not null)
        {
            sql.Append(" AND e.oblast_code = @oblast");
            args.Add("oblast", q.OblastCode);
        }
        if (q.Categories is { Count: > 0 })
        {
            sql.Append(" AND e.category = ANY(@categories)");
            args.Add("categories", q.Categories.ToArray());
        }
        sql.Append(" ORDER BY e.started_at, e.id LIMIT @limit");

        await using var conn = await db.OpenConnectionAsync(ct);
        var rows = (await conn.QueryAsync<EventRow>(
            new CommandDefinition(sql.ToString(), args, cancellationToken: ct))).ToList();
        var truncated = rows.Count > TimelineLimit;
        var items = rows.Take(TimelineLimit).Select(r => r.ToDto()).ToList();
        return new TimelineDto(q.From, q.To, items, truncated);
    }

    /// <summary>Loads events by id without visibility filtering so the hub can decide per layer.</summary>
    public async Task<IReadOnlyList<EventDto>> ByIdsAsync(IReadOnlyCollection<long> ids, CancellationToken ct)
    {
        if (ids.Count == 0)
        {
            return [];
        }
        var sql = $"{SelectColumns} WHERE e.id = ANY(@ids)";
        await using var conn = await db.OpenConnectionAsync(ct);
        var rows = await conn.QueryAsync<EventRow>(
            new CommandDefinition(sql, new { ids = ids.ToArray() }, cancellationToken: ct));
        return rows.Select(r => r.ToDto()).ToList();
    }

    /// <summary>Returns ids modified since <paramref name="since"/> (DB clock), used when resyncing after a gap.</summary>
    public async Task<IReadOnlyList<long>> ChangedSinceAsync(DateTimeOffset since, CancellationToken ct)
    {
        const string sql = """
            SELECT e.id FROM events e
            WHERE e.updated_at > @since OR e.created_at > @since
            """;
        await using var conn = await db.OpenConnectionAsync(ct);
        var ids = await conn.QueryAsync<long>(
            new CommandDefinition(sql, new { since = since.UtcDateTime }, cancellationToken: ct));
        return ids.ToList();
    }
}
