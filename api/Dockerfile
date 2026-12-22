# syntax=docker/dockerfile:1
# Builds the API image. Run from the repo root since it pulls in config/worker.yaml:
#   docker build -f api/Dockerfile -t emap-api:dev .
# api/Dockerfile.dockerignore is an allowlist, so the root .dockerignore isn't used here.
# Image digests pulled on 2026-12-21 from mcr.microsoft.com (multi-arch):
#   mcr.microsoft.com/dotnet/sdk:10.0
#   mcr.microsoft.com/dotnet/aspnet:10.0-noble-chiseled
# When bumping these, re-resolve both digests, rebuild, and run ops/check-web-image.ps1.

# --- build ---
FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:75e4e163eab3277548a21815b44d3ac4aef3ecfd86150ab7543ba9074555dc2e AS build
WORKDIR /src
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1

# Restore first so Docker caches packages unless the csproj or package versions change.
COPY api/global.json api/Directory.Build.props api/Directory.Packages.props api/.editorconfig api/
COPY api/src/Emap.Api/Emap.Api.csproj api/src/Emap.Api/
RUN --mount=type=cache,target=/root/.nuget/packages \
    dotnet restore api/src/Emap.Api/Emap.Api.csproj

COPY api/src/ api/src/
RUN --mount=type=cache,target=/root/.nuget/packages \
    dotnet publish api/src/Emap.Api/Emap.Api.csproj -c Release -o /app --no-restore -p:UseAppHost=false

# --- runtime ---
# Chiseled image has no shell or package manager, just the .NET runtime and our app.
FROM mcr.microsoft.com/dotnet/aspnet:10.0-noble-chiseled@sha256:b0d2fb5222beaf8dd6501192a8cafbef42a04fcfcc72602ecd4c4e756aacc2fb

WORKDIR /app
COPY --from=build /app ./
# Share worker.yaml directly so categories and the trust threshold stay in one place.
COPY config/worker.yaml config/worker.yaml

ENV ASPNETCORE_HTTP_PORTS=8080 \
    WORKER_CONFIG_PATH=/app/config/worker.yaml \
    LOG_FORMAT=json \
    DOTNET_CLI_TELEMETRY_OPTOUT=1

USER 10001:10001
EXPOSE 8080

# Healthcheck runs via docker-compose.yml (`dotnet Emap.Api.dll healthcheck`) since there's no curl here.
ENTRYPOINT ["dotnet", "Emap.Api.dll"]
