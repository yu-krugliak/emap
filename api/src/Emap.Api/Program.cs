using System.Text.Encodings.Web;
using System.Text.Unicode;
using Dapper;
using Emap.Api.Alerts;
using Emap.Api.Categories;
using Emap.Api.Config;
using Emap.Api.Events;
using Emap.Api.Feedback;
using Emap.Api.Health;
using Emap.Api.Observability;
using Emap.Api.Realtime;
using Emap.Api.Regions;
using Npgsql;

if (args is ["healthcheck"])
{
    return await HealthEndpoints.RunCliAsync();
}

DefaultTypeMap.MatchNamesWithUnderscores = true;

var builder = WebApplication.CreateBuilder(args);
builder.AddEmapLogging();
builder.AddEmapTelemetry();

var services = builder.Services;
// Load settings and worker.yaml lazily so tests can override config, then validate them before startup below.
services.AddSingleton(sp => ApiSettings.Load(sp.GetRequiredService<IConfiguration>()));
services.AddSingleton(sp => WorkerConfig.Load(sp.GetRequiredService<ApiSettings>().WorkerConfigPath));
services.AddSingleton(TimeProvider.System);
services.AddSingleton(sp => new NpgsqlDataSourceBuilder(sp.GetRequiredService<ApiSettings>().ConnectionString)
    .Build());

services.AddSingleton<EventQueries>();
services.AddSingleton<RegionsCache>();
services.AddSingleton<ListenerStatus>();
services.AddSingleton<SubscriptionRegistry>();
services.AddSingleton<EventBroadcaster>();
services.AddSingleton<ApiMetrics>();
services.AddSingleton(sp => new AlertsState(sp.GetRequiredService<TimeProvider>())
{
    Enabled = sp.GetRequiredService<ApiSettings>().AlertsEnabled,
});
services.AddHostedService<EventsNotificationListener>();
services.AddHostedService<AlertsPoller>();

services.AddHttpClient(AlertsPoller.HttpClientName, (sp, client) =>
{
    client.BaseAddress = sp.GetRequiredService<ApiSettings>().AlertsBaseUrl;
    client.Timeout = TimeSpan.FromSeconds(10);
    client.DefaultRequestHeaders.UserAgent.ParseAdd("emap-api/1.0");
});
services.AddHttpClient(HealthEndpoints.HttpClientName);

// Keep Ukrainian text as raw UTF-8 instead of \uXXXX escapes, which cuts payload size roughly in half.
var jsonEncoder = JavaScriptEncoder.Create(UnicodeRanges.All);
services.ConfigureHttpJsonOptions(o => o.SerializerOptions.Encoder = jsonEncoder);
services.AddProblemDetails();
services.AddSignalR(o =>
    {
        o.EnableDetailedErrors = false;
        o.MaximumReceiveMessageSize = 8 * 1024;
    })
    .AddJsonProtocol(o => o.PayloadSerializerOptions.Encoder = jsonEncoder);
services.Configure<ForwardedHeadersOptions>(o =>
{
    // The API isn't exposed directly; only nginx talks to it and overwrites X-Forwarded-For with the real client IP,
    // so trusting that single hop is safe.
    o.ForwardedHeaders = Microsoft.AspNetCore.HttpOverrides.ForwardedHeaders.XForwardedFor
        | Microsoft.AspNetCore.HttpOverrides.ForwardedHeaders.XForwardedProto;
    o.KnownIPNetworks.Clear();
    o.KnownProxies.Clear();
    o.ForwardLimit = 1;
});
services.AddFeedbackRateLimit();

var app = builder.Build();

try
{
    _ = app.Services.GetRequiredService<ApiSettings>();
    _ = app.Services.GetRequiredService<WorkerConfig>();
}
catch (ConfigurationException ex)
{
    // Only print field names here so we don't accidentally leak passwords or tokens.
    await Console.Error.WriteLineAsync("error: invalid API configuration:");
    foreach (var error in ex.Errors)
    {
        await Console.Error.WriteLineAsync("  " + error);
    }
    return 2;
}

app.UseForwardedHeaders();
app.UseExceptionHandler();
app.UseStatusCodePages();
app.UseRateLimiter();

app.MapCategoriesEndpoints();
app.MapRegionsEndpoints();
app.MapEventsEndpoints();
app.MapFeedbackEndpoints();
app.MapAlertsEndpoints();
app.MapHealthEndpoints();
app.MapHub<EventsHub>(EventsHub.Path);

await app.RunAsync();
return 0;

/// <summary>Kept public so integration tests can spin up the app via WebApplicationFactory.</summary>
public partial class Program;
