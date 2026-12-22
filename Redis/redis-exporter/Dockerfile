# The tag's leading "v" belongs inside the ARG: Renovate's dockerfile manager
# resolves a FROM whose tag is exactly an ARG reference, and not one that
# concatenates a literal with it.
ARG REDIS_EXPORTER_VERSION="v1.100.0"
ARG REDIS_EXPORTER_IMAGE_DIGEST="sha256:726d1dfe7f19aba7118541081a4991e367f6e6fda012756ab3cea3a3a9852ea9"
ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/oliver006/redis_exporter:${REDIS_EXPORTER_VERSION}@${REDIS_EXPORTER_IMAGE_DIGEST}

ENV TZ=UTC
