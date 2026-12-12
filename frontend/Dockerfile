# Production web image: build the frontend with Node from the committed lockfile, serve it with nginx.
# Build context: frontend/ (see frontend/.dockerignore). Built by `docker compose build web` (docker-compose.yml).
#
# Base images are pinned by digest; the tag is for humans only (Docker uses the digest). The digests are the
# multi-arch index digests resolved on 2026-12-12. backend/tests/test_deploy_drift.py fails if a FROM line here
# loses its digest or if the Node major version stops satisfying frontend/package.json "engines".
#
# The nginx configuration is NOT baked in: Compose mounts deploy/nginx/ read-only, so a config change needs no
# rebuild. The stock default.conf is removed so that this image never serves anything unless that configuration
# (with Basic Auth) is mounted.

FROM node:24.24.0-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4 AS build
WORKDIR /app
# Dependencies first, so source edits reuse this layer. `npm ci` installs exactly what package-lock.json records
# and fails if package.json and the lockfile disagree.
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
RUN npm run build

FROM nginx:1.30.9-alpine@sha256:f4d899d80aace5e118306956588eb256be0a1bcac97058d98e4788cd1c9082d5
RUN rm -f /etc/nginx/conf.d/default.conf && rm -rf /usr/share/nginx/html/*
COPY --from=build /app/dist /usr/share/nginx/html
