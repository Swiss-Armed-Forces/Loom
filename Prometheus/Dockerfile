# Image version
ARG PROMETHEUS_IMAGE_VERSION="v3.17.0"
ARG PROMETHEUS_IMAGE_DIGEST="sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/prom/prometheus:${PROMETHEUS_IMAGE_VERSION}@${PROMETHEUS_IMAGE_DIGEST}

CMD ["--web.enable-admin-api", "--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus"]
