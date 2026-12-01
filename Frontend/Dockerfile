# Image version
# tasselo
ARG NODE_IMAGE_VERSION="24.19.0-alpine3.23"
ARG NODE_IMAGE_DIGEST="sha256:244cc2b53f46f9e876304391d17682b0ddae9ac33491f4857e25e35a36ba7995"
# nginx numbers its stable branches with an even minor and its mainline with an
# odd one. This image is the only part of Loom a user reaches directly, and an
# appliance has no upgrade path, so it tracks the stable branch; the
# docker.io/nginx rule in renovate.json holds the bump group to it.
ARG NGINX_IMAGE_VERSION="1.30.8-alpine3.24"
ARG NGINX_IMAGE_DIGEST="sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3"

ARG DOCKER_REGISTRY="docker.io"
# The node stages build for the build host's architecture, not the target's.
# Under QEMU user-mode emulation `pnpm install` dies with `uncaught target
# signal 4 (Illegal instruction)` and then hangs, holding the runner until the
# job times out rather than failing. Nothing these stages produce is
# architecture-specific - `pnpm run build` emits static JS/CSS into /code/dist -
# so running them natively is both correct and far faster than emulating them.
# Only `production` below stays per-architecture, because nginx is a real binary.
#
# NOTE: this makes `dev` carry the build host's architecture, so a cross-built
# `dev` image is wrong by construction. That is why publish_dev_images builds
# amd64 only; see `.gitlab-ci.yml`. Building on the machine that runs the image
# - any `up --development` - is unaffected, since there BUILDPLATFORM is the
# target platform.
FROM --platform=$BUILDPLATFORM ${DOCKER_REGISTRY}/node:${NODE_IMAGE_VERSION}@${NODE_IMAGE_DIGEST} AS base
WORKDIR /code
# Copy dependencies separately and install them once
ARG PNPM_VERSION="10.32.1"
RUN set -exu \
  && npm install -g "pnpm@$PNPM_VERSION"
COPY \
  package.json \
  pnpm-workspace.yaml \
  pnpm-lock.yaml \
  .npmrc \
  ./
COPY patches patches
RUN set -exu \
  && pnpm install --frozen-lockfile
COPY ./ ./

FROM base AS dev
CMD [ "pnpm", "dev" ]

FROM base AS build
ENV NODE_ENV=production
RUN set -exu \
  && pnpm run build

FROM ${DOCKER_REGISTRY}/nginx:${NGINX_IMAGE_VERSION}@${NGINX_IMAGE_DIGEST} AS production
# Set a timezone
ENV TZ=UTC
RUN set -exu \
  && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
  && echo $TZ > /etc/timezone
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=build /code/dist/ /usr/share/nginx/html/
