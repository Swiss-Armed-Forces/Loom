# The tag's leading "v" belongs inside the ARG: Renovate's dockerfile manager
# resolves a FROM whose tag is exactly an ARG reference, and not one that
# concatenates a literal with it.
ARG ELASTICSEARCH_EXPORTER_VERSION="v1.10.0"
ARG ELASTICSEARCH_EXPORTER_IMAGE_DIGEST="sha256:a6a4d4403f670faf6a94b8c7f9adbca3ead91f26dd64e5ccf95fa69025dc6e58"
ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/prometheuscommunity/elasticsearch-exporter:${ELASTICSEARCH_EXPORTER_VERSION}@${ELASTICSEARCH_EXPORTER_IMAGE_DIGEST}

ENV TZ=UTC
