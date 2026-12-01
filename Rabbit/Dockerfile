# Image version
ARG RABBIT_IMAGE_VERSION="4.4.1-management-alpine"
ARG RABBIT_IMAGE_DIGEST="sha256:e65f02835cd4c3d2160e5b983e2212be11432b1b4b59602f466e07cec5431e94"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/rabbitmq:${RABBIT_IMAGE_VERSION}@${RABBIT_IMAGE_DIGEST}

# Set a timezone
ENV TZ=UTC
RUN set -exu \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone

COPY --chown=rabbitmq:rabbitmq enabled_plugins /etc/rabbitmq/enabled_plugins
