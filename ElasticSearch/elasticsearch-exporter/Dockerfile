# The tag's leading "v" belongs inside the ARG: Renovate's dockerfile manager
# resolves a FROM whose tag is exactly an ARG reference, and not one that
# concatenates a literal with it.
ARG ELASTICSEARCH_EXPORTER_VERSION="v1.11.0"
ARG ELASTICSEARCH_EXPORTER_IMAGE_DIGEST="sha256:a056739b095df4baaa076f0b31321394233da9a240eeada2623d1b028b7ee7a6"
ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/prometheuscommunity/elasticsearch-exporter:${ELASTICSEARCH_EXPORTER_VERSION}@${ELASTICSEARCH_EXPORTER_IMAGE_DIGEST}

ENV TZ=UTC
