# syntax=docker/dockerfile:1
# tg-listener image. Both stages have to use the same Debian (trixie) and Python minor (3.14)
# because we copy the venv straight over, so libc and the Python build need to match.
# Digests pinned on 2026-11-28 via `docker buildx imagetools inspect <tag>` (multi-arch index):
#   ghcr.io/astral-sh/uv:python3.14-trixie-slim
#   python:3.14-slim-trixie
# To bump them: re-run inspect, swap both digests, rebuild, and run ops/check-image.ps1.

# --- builder
FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim@sha256:b093dbbd7963c765325ecdf866d42915f5327e135569f9dae9c77cac63559bf2 AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Install deps first so Docker caches this layer until uv.lock changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Now install the app itself (non-editable so we don't need src/ at runtime).
# Hatchling needs README.md because of `readme =` in pyproject.toml.
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# --- runtime
FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

# Unprivileged user with no shell or home dir. We set /data/session to 0700 owned by emap
# so a fresh named volume mounted there inherits the owner and permissions.
RUN groupadd --gid 10001 emap \
 && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --no-create-home emap \
 && mkdir -p /data/session \
 && chown emap:emap /data/session \
 && chmod 0700 /data/session

WORKDIR /app
COPY --from=builder --chown=emap:emap /app/.venv /app/.venv
COPY --chown=emap:emap alembic/ alembic/
COPY --chown=emap:emap alembic.ini ./
COPY --chown=emap:emap config/worker.yaml config/worker.yaml

# Put the venv on PATH so `emap` and `alembic` work directly (the compose migrate service
# overrides entrypoint with `alembic`). Unbuffered so JSON logs show up in `docker logs` right away.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TG_SESSION_DIR=/data/session

USER emap

# Healthcheck lives in docker-compose.yml instead of here, so one-off `login`/`check`
# containers don't get health-checked.
ENTRYPOINT ["emap"]
CMD ["run"]
