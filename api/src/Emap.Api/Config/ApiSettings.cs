using Npgsql;

namespace Emap.Api.Config;

/// <summary>App config loaded from env vars (or overridden in tests).</summary>
internal sealed record ApiSettings
{
    public required string ConnectionString { get; init; }
    public required string WorkerConfigPath { get; init; }
    public string? AlertsToken { get; init; }
    public required Uri AlertsBaseUrl { get; init; }
    public TimeSpan AlertsPollInterval { get; init; } = TimeSpan.FromSeconds(15);
    public Uri? ListenerHealthUrl { get; init; }
    public Uri? WorkerHealthUrl { get; init; }
    public int FeedbackPermitLimit { get; init; } = 5;
    public TimeSpan FeedbackWindow { get; init; } = TimeSpan.FromMinutes(10);

    public bool AlertsEnabled => !string.IsNullOrWhiteSpace(AlertsToken);

    /// <summary>
    /// Loads and validates all settings. Throws <see cref="ConfigurationException"/> with only the
    /// offending field names so we never echo passwords or tokens.
    /// </summary>
    public static ApiSettings Load(IConfiguration config)
    {
        var errors = new List<string>();

        var dbUrl = config["API_DATABASE_URL"];
        string connectionString = "";
        if (string.IsNullOrWhiteSpace(dbUrl))
        {
            errors.Add("API_DATABASE_URL: required");
        }
        else if (!TryParseDatabaseUrl(dbUrl, out connectionString))
        {
            errors.Add("API_DATABASE_URL: not a postgresql:// URL or Npgsql connection string");
        }

        var workerConfig = config["WORKER_CONFIG_PATH"];
        if (string.IsNullOrWhiteSpace(workerConfig))
        {
            workerConfig = "config/worker.yaml";
        }

        var alertsBase = ParseUri(config, "ALERTS_IN_UA_BASE_URL", errors)
            ?? new Uri("https://api.alerts.in.ua/");
        var listenerHealth = ParseUri(config, "LISTENER_HEALTH_URL", errors);
        var workerHealth = ParseUri(config, "WORKER_HEALTH_URL", errors);

        var permitLimit = ParseInt(config, "FEEDBACK_RATE_LIMIT", 5, errors);
        var windowSeconds = ParseInt(config, "FEEDBACK_RATE_WINDOW_SECONDS", 600, errors);
        var pollSeconds = ParseInt(config, "ALERTS_POLL_SECONDS", 15, errors);
        if (pollSeconds is > 0 and < 7)
        {
            // alerts.in.ua has a soft limit of ~8-10 requests/min per IP.
            errors.Add("ALERTS_POLL_SECONDS: must be at least 7");
        }

        if (errors.Count > 0)
        {
            throw new ConfigurationException(errors);
        }

        return new ApiSettings
        {
            ConnectionString = connectionString,
            WorkerConfigPath = workerConfig,
            AlertsToken = string.IsNullOrWhiteSpace(config["ALERTS_IN_UA_TOKEN"])
                ? null
                : config["ALERTS_IN_UA_TOKEN"]!.Trim(),
            AlertsBaseUrl = alertsBase,
            AlertsPollInterval = TimeSpan.FromSeconds(pollSeconds),
            ListenerHealthUrl = listenerHealth,
            WorkerHealthUrl = workerHealth,
            FeedbackPermitLimit = permitLimit,
            FeedbackWindow = TimeSpan.FromSeconds(windowSeconds),
        };
    }

    /// <summary>
    /// Handles both the <c>postgresql://user:pw@host:5432/db</c> URL format used across the repo
    /// (including a <c>+asyncpg</c> driver suffix) and standard Npgsql connection strings.
    /// </summary>
    internal static bool TryParseDatabaseUrl(string value, out string connectionString)
    {
        connectionString = "";
        value = value.Trim();
        if (!value.Contains("://", StringComparison.Ordinal))
        {
            try
            {
                connectionString = new NpgsqlConnectionStringBuilder(value).ConnectionString;
                return !string.IsNullOrEmpty(connectionString);
            }
            catch (ArgumentException)
            {
                return false;
            }
        }

        if (!Uri.TryCreate(value, UriKind.Absolute, out var uri))
        {
            return false;
        }
        var scheme = uri.Scheme.Split('+')[0];
        if (scheme is not ("postgresql" or "postgres"))
        {
            return false;
        }

        var builder = new NpgsqlConnectionStringBuilder
        {
            Host = uri.Host,
            Port = uri.IsDefaultPort || uri.Port <= 0 ? 5432 : uri.Port,
            Database = Uri.UnescapeDataString(uri.AbsolutePath.TrimStart('/')),
        };
        var userInfo = uri.UserInfo.Split(':', 2);
        if (userInfo[0].Length > 0)
        {
            builder.Username = Uri.UnescapeDataString(userInfo[0]);
        }
        if (userInfo.Length == 2)
        {
            builder.Password = Uri.UnescapeDataString(userInfo[1]);
        }
        if (string.IsNullOrEmpty(builder.Host) || string.IsNullOrEmpty(builder.Database))
        {
            return false;
        }
        builder.ApplicationName = "emap-api";
        connectionString = builder.ConnectionString;
        return true;
    }

    private static Uri? ParseUri(IConfiguration config, string key, List<string> errors)
    {
        var raw = config[key];
        if (string.IsNullOrWhiteSpace(raw))
        {
            return null;
        }
        if (Uri.TryCreate(raw.Trim(), UriKind.Absolute, out var uri)
            && (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps))
        {
            return uri;
        }
        errors.Add($"{key}: not an http(s) URL");
        return null;
    }

    private static int ParseInt(IConfiguration config, string key, int fallback, List<string> errors)
    {
        var raw = config[key];
        if (string.IsNullOrWhiteSpace(raw))
        {
            return fallback;
        }
        if (int.TryParse(raw, System.Globalization.CultureInfo.InvariantCulture, out var value) && value > 0)
        {
            return value;
        }
        errors.Add($"{key}: not a positive integer");
        return fallback;
    }
}

internal sealed class ConfigurationException(IReadOnlyList<string> errors)
    : Exception("invalid API configuration: " + string.Join("; ", errors))
{
    public IReadOnlyList<string> Errors { get; } = errors;
}
