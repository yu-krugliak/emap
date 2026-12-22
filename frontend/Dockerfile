# syntax=docker/dockerfile:1
# Builds the Vite frontend and serves it via nginx (which also handles TLS and
# proxies /api, /hubs, and /health to the API).
# Build locally with: docker build -t emap-frontend:dev frontend
# Pinned multi-arch digests from Docker Hub (as of 2026-12-21):
#   node:24-bookworm-slim
#   nginxinc/nginx-unprivileged:1.30-alpine
# When bumping these, grab fresh digests for both, rebuild, and run ops/check-web-image.ps1.

# --- build stage ---
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS build
WORKDIR /app
ENV CI=true

COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund

COPY index.html vite.config.ts tsconfig.json ./
COPY public/ public/
COPY src/ src/
# Optional basemap overrides; defaults (darkened OSM) live in src/features/map/MapView.tsx
ARG VITE_TILE_URL
ARG VITE_TILE_ATTRIBUTION
ARG VITE_TILE_DARKEN
RUN npx vite build

# --- runtime stage ---
# Non-root (uid 101), listens on 8080 for HTTP and 8443 for HTTPS
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03

COPY nginx/default.conf /etc/nginx/conf.d/default.conf
COPY nginx/emap-common.inc /etc/nginx/emap-common.inc
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 8080 8443
