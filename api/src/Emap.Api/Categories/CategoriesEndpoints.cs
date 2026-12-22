using Emap.Api.Config;

namespace Emap.Api.Categories;

internal sealed record CategoryDto(string Code, string LabelUk, string Color, string Icon, int TtlMinutes, bool IsLayer);

/// <summary>Category catalog exposed to the frontend from worker.yaml, keeping the file's ordering.</summary>
internal sealed record CatalogDto(IReadOnlyList<CategoryDto> Categories, decimal DisplayThreshold);

internal static class CategoriesEndpoints
{
    // Maps category codes to frontend icon glyphs; anything unrecognized falls back to "dot".
    private static readonly Dictionary<string, string> Icons = new(StringComparer.Ordinal)
    {
        ["air_alert"] = "siren",
        ["drone"] = "drone",
        ["missile"] = "missile",
        ["kab"] = "bomb",
        ["fire"] = "flame",
        ["infrastructure"] = "bolt",
        ["natural"] = "wave",
        ["technogenic"] = "factory",
        ["transport"] = "car",
        ["other"] = "dot",
    };

    public static CatalogDto Build(WorkerConfig config) => new(
        config.Categories
            .Select(c => new CategoryDto(
                c.Code, c.LabelUk, c.Color, Icons.GetValueOrDefault(c.Code, "dot"), c.TtlMinutes, c.IsLayer))
            .ToList(),
        config.DisplayThreshold);

    public static void MapCategoriesEndpoints(this IEndpointRouteBuilder app)
    {
        app.MapGet("/api/categories", (WorkerConfig config, HttpContext http) =>
        {
            http.Response.Headers.CacheControl = "public, max-age=300";
            return Results.Ok(Build(config));
        });
    }
}
