using System.Globalization;
using YamlDotNet.Serialization;
using YamlDotNet.Serialization.NamingConventions;

namespace Emap.Api.Config;

/// <summary>
/// Subset of <c>config/worker.yaml</c> that the API cares about: category labels, colors, TTLs,
/// and the community trust display threshold. The worker owns the file and we just read it so
/// both services stay in sync.
/// </summary>
internal sealed record WorkerConfig(IReadOnlyList<CategoryConfig> Categories, decimal DisplayThreshold)
{
    /// <summary>Rendered as its own oblast-tint layer rather than individual events.</summary>
    public const string AirAlertCategory = "air_alert";

    public static WorkerConfig Load(string path)
    {
        string yaml;
        try
        {
            yaml = File.ReadAllText(path);
        }
        catch (IOException ex)
        {
            throw new ConfigurationException([$"WORKER_CONFIG_PATH: cannot read the file ({ex.GetType().Name})"]);
        }
        catch (UnauthorizedAccessException)
        {
            throw new ConfigurationException(["WORKER_CONFIG_PATH: cannot read the file (access denied)"]);
        }
        return Parse(yaml);
    }

    public static WorkerConfig Parse(string yaml)
    {
        var deserializer = new DeserializerBuilder()
            .WithNamingConvention(UnderscoredNamingConvention.Instance)
            .IgnoreUnmatchedProperties()
            .Build();

        RawConfig raw;
        try
        {
            raw = deserializer.Deserialize<RawConfig?>(yaml) ?? new RawConfig();
        }
        catch (YamlDotNet.Core.YamlException)
        {
            throw new ConfigurationException(["WORKER_CONFIG_PATH: not valid YAML"]);
        }

        var errors = new List<string>();
        var categories = new List<CategoryConfig>();
        foreach (var (code, cat) in raw.Categories ?? [])
        {
            if (cat is null || string.IsNullOrWhiteSpace(cat.LabelUk) || !IsHexColor(cat.Color))
            {
                errors.Add($"categories.{code}: needs label_uk and a #RRGGBB color");
                continue;
            }
            categories.Add(new CategoryConfig(
                code,
                cat.LabelUk.Trim(),
                cat.Color!.ToUpperInvariant(),
                cat.TtlMinutes is > 0 ? cat.TtlMinutes.Value : 60,
                IsLayer: code == AirAlertCategory));
        }
        if (categories.Count == 0)
        {
            errors.Add("categories: at least one category is required");
        }

        var threshold = raw.Credibility?.DisplayThreshold;
        if (threshold is null or < 0 or > 1)
        {
            errors.Add("credibility.display_threshold: required, in [0, 1]");
        }

        if (errors.Count > 0)
        {
            throw new ConfigurationException(errors);
        }
        return new WorkerConfig(categories, decimal.Round(threshold!.Value, 3));
    }

    public bool IsEventCategory(string code) =>
        code != AirAlertCategory && Categories.Any(c => c.Code == code);

    private static bool IsHexColor(string? value) =>
        value is { Length: 7 } && value[0] == '#'
        && int.TryParse(value.AsSpan(1), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out _);

    // YamlDotNet requires setters, so these only mirror the keys we actually deserialize.
    private sealed class RawConfig
    {
        public Dictionary<string, RawCategory?>? Categories { get; set; }
        public RawCredibility? Credibility { get; set; }
    }

    private sealed class RawCategory
    {
        public string? LabelUk { get; set; }
        public string? Color { get; set; }
        public int? TtlMinutes { get; set; }
    }

    private sealed class RawCredibility
    {
        public decimal? DisplayThreshold { get; set; }
    }
}

internal sealed record CategoryConfig(string Code, string LabelUk, string Color, int TtlMinutes, bool IsLayer);
