using System.Collections.Immutable;
using System.Text.Json;

namespace Emap.Api.Alerts;

internal static class AlertLevel
{
    public const string Active = "active";
    public const string Partial = "partial";
    public const string None = "none";
}

public sealed record OblastAlertDto(string Code, string State);

/// <summary>Payload for <c>GET /api/alerts</c> and the hub's <c>AlertChanged</c> push.</summary>
public sealed record AlertsDto(bool Enabled, DateTimeOffset? UpdatedAt, IReadOnlyList<OblastAlertDto> Oblasts);

/// <summary>
/// Parses the 27-char JSON string from alerts.in.ua's <c>/v1/iot/active_air_raid_alerts_by_oblast.json</c>.
/// Each position maps to a fixed region: <c>A</c> = full oblast alert, <c>P</c> = partial (some raions/hromadas),
/// <c>N</c> = no alert.
/// </summary>
internal static class AlertsParser
{
    /// <summary>КАТОТТГ codes matching the exact order alerts.in.ua returns.</summary>
    public static readonly ImmutableArray<string> OblastOrder =
    [
        "UA01000000000013043", // Автономна Республіка Крим
        "UA07000000000024379", // Волинська
        "UA05000000000010236", // Вінницька
        "UA12000000000090473", // Дніпропетровська
        "UA14000000000091971", // Донецька
        "UA18000000000041385", // Житомирська
        "UA21000000000011690", // Закарпатська
        "UA23000000000064947", // Запорізька
        "UA26000000000069363", // Івано-Франківська
        "UA80000000000093317", // м. Київ
        "UA32000000000030281", // Київська
        "UA35000000000016081", // Кіровоградська
        "UA44000000000018893", // Луганська
        "UA46000000000026241", // Львівська
        "UA48000000000039575", // Миколаївська
        "UA51000000000030770", // Одеська
        "UA53000000000028050", // Полтавська
        "UA56000000000066151", // Рівненська
        "UA85000000000065278", // м. Севастополь
        "UA59000000000057109", // Сумська
        "UA61000000000060328", // Тернопільська
        "UA63000000000041885", // Харківська
        "UA65000000000030969", // Херсонська
        "UA68000000000099709", // Хмельницька
        "UA71000000000010357", // Черкаська
        "UA73000000000044923", // Чернівецька
        "UA74000000000025378", // Чернігівська
    ];

    /// <summary>Parses the raw response body and throws <see cref="FormatException"/> if anything looks off.</summary>
    public static IReadOnlyList<OblastAlertDto> Parse(string body)
    {
        string? states;
        try
        {
            states = JsonSerializer.Deserialize<string>(body);
        }
        catch (JsonException ex)
        {
            throw new FormatException("alerts body is not a JSON string", ex);
        }
        if (states is null || states.Length != OblastOrder.Length)
        {
            throw new FormatException($"alerts string must have {OblastOrder.Length} characters");
        }

        var result = new List<OblastAlertDto>(OblastOrder.Length);
        for (var i = 0; i < states.Length; i++)
        {
            var level = states[i] switch
            {
                'A' => AlertLevel.Active,
                'P' => AlertLevel.Partial,
                'N' => AlertLevel.None,
                _ => throw new FormatException($"unknown alert state at position {i}"),
            };
            result.Add(new OblastAlertDto(OblastOrder[i], level));
        }
        return result;
    }
}

/// <summary>In-memory snapshot of the latest alert state.</summary>
internal sealed class AlertsState(TimeProvider time)
{
    private readonly Lock _lock = new();
    private IReadOnlyList<OblastAlertDto> _oblasts = [];
    private DateTimeOffset? _updatedAt;

    public bool Enabled { get; set; }

    public DateTimeOffset? LastSuccessAt
    {
        get
        {
            lock (_lock)
            {
                return _updatedAt;
            }
        }
    }

    public AlertsDto Snapshot()
    {
        lock (_lock)
        {
            return new AlertsDto(Enabled, _updatedAt, Enabled ? _oblasts : []);
        }
    }

    /// <summary>Saves a poll result and returns true if any oblast actually changed.</summary>
    public bool Update(IReadOnlyList<OblastAlertDto>? oblasts)
    {
        lock (_lock)
        {
            _updatedAt = time.GetUtcNow();
            if (oblasts is null || oblasts.SequenceEqual(_oblasts))
            {
                return false;
            }
            _oblasts = oblasts;
            return true;
        }
    }
}
