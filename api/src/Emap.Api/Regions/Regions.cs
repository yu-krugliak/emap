using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Text.Unicode;
using Dapper;
using Npgsql;

namespace Emap.Api.Regions;

internal static partial class RegionCodes
{
    /// <summary>Shorthand code for the whole country in region routes and hub groups.</summary>
    public const string Country = "UA";

    public static bool IsKatottg(string? code) => code is not null && KatottgPattern().IsMatch(code);

    [GeneratedRegex("^UA[0-9]{17}$")]
    private static partial Regex KatottgPattern();
}

/// <summary>
/// Simplified GeoJSON boundaries for oblasts (plus Kyiv and Sevastopol, category K).
/// The gazetteer only changes on a manual reload, so we cache the serialized bytes in memory
/// for the life of the process (failed loads aren't cached).
/// </summary>
internal sealed class RegionsCache(NpgsqlDataSource db) : IDisposable
{
    private const string Sql = """
        SELECT
            katottg_code AS code,
            name,
            ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, 0.008), 5) AS geometry_json,
            ST_X(centroid) AS lon,
            ST_Y(centroid) AS lat
        FROM gazetteer
        WHERE (level = 'oblast' OR katottg_category = 'K')
          AND geometry IS NOT NULL
          AND katottg_code IS NOT NULL
        ORDER BY name
        """;

    private readonly SemaphoreSlim _gate = new(1, 1);
    private byte[]? _bytes;

    public async Task<byte[]> GetAsync(CancellationToken ct)
    {
        if (_bytes is { } cached)
        {
            return cached;
        }
        await _gate.WaitAsync(ct);
        try
        {
            if (_bytes is null)
            {
                await using var conn = await db.OpenConnectionAsync(ct);
                var rows = await conn.QueryAsync<RegionRow>(new CommandDefinition(Sql, cancellationToken: ct));
                _bytes = Render(rows);
            }
            return _bytes;
        }
        finally
        {
            _gate.Release();
        }
    }

    public void Dispose() => _gate.Dispose();

    private static byte[] Render(IEnumerable<RegionRow> rows)
    {
        using var stream = new MemoryStream();
        var options = new JsonWriterOptions { Encoder = JavaScriptEncoder.Create(UnicodeRanges.All) };
        using (var w = new Utf8JsonWriter(stream, options))
        {
            w.WriteStartObject();
            w.WriteString("type", "FeatureCollection");
            w.WriteStartArray("features");
            foreach (var row in rows)
            {
                if (string.IsNullOrEmpty(row.GeometryJson))
                {
                    continue;
                }
                w.WriteStartObject();
                w.WriteString("type", "Feature");
                w.WriteString("id", row.Code);
                w.WriteStartObject("properties");
                w.WriteString("code", row.Code);
                w.WriteString("name", row.Name);
                if (row.Lon is { } lon && row.Lat is { } lat)
                {
                    w.WriteNumber("lon", Math.Round(lon, 5));
                    w.WriteNumber("lat", Math.Round(lat, 5));
                }
                w.WriteEndObject();
                w.WritePropertyName("geometry");
                w.WriteRawValue(row.GeometryJson, skipInputValidation: false);
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteEndObject();
        }
        return stream.ToArray();
    }

    private sealed class RegionRow
    {
        public string Code { get; init; } = "";
        public string Name { get; init; } = "";
        public string? GeometryJson { get; init; }
        public double? Lon { get; init; }
        public double? Lat { get; init; }
    }
}

internal static class RegionsEndpoints
{
    public static void MapRegionsEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapGet("/api/regions", async (RegionsCache cache, HttpContext http, CancellationToken ct) =>
        {
            var bytes = await cache.GetAsync(ct);
            http.Response.Headers.CacheControl = "public, max-age=3600";
            return Results.Bytes(bytes, "application/geo+json; charset=utf-8");
        });
    }
}
