# The tag's leading "v" belongs inside the ARG: Renovate's dockerfile manager
# resolves a FROM whose tag is exactly an ARG reference, and not one that
# concatenates a literal with it.
ARG REDIS_EXPORTER_VERSION="v1.82.0"
ARG REDIS_EXPORTER_IMAGE_DIGEST="sha256:6a97d4dd743b533e1f950c677b87d880e44df363c61af3f406fc9e53ed65ee03"
ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/oliver006/redis_exporter:${REDIS_EXPORTER_VERSION}@${REDIS_EXPORTER_IMAGE_DIGEST}

ENV TZ=UTC
