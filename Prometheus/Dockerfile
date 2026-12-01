# Image version
ARG PROMETHEUS_IMAGE_VERSION="v3.14.0"
ARG PROMETHEUS_IMAGE_DIGEST="sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/prom/prometheus:${PROMETHEUS_IMAGE_VERSION}@${PROMETHEUS_IMAGE_DIGEST}

CMD ["--web.enable-admin-api", "--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus"]
