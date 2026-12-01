# SeaweedFS Image
# https://hub.docker.com/r/chrislusf/seaweedfs
ARG SEAWEEDFS_IMAGE_VERSION="4.42_full"
ARG SEAWEEDFS_IMAGE_DIGEST="sha256:8b4eb7c10dc087ca45113ac237c7562d2bb0c6ef79038e6aabffaf1781919f8a"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/chrislusf/seaweedfs:${SEAWEEDFS_IMAGE_VERSION}@${SEAWEEDFS_IMAGE_DIGEST}

# Set timezone to UTC
ENV TZ=UTC

# SeaweedFS ports:
# 9333 - Master HTTP
# 19333 - Master gRPC
# 8080 - Volume HTTP
# 18080 - Volume gRPC
# 8888 - Filer HTTP
# 18888 - Filer gRPC
# 8333 - S3 API
EXPOSE 9333 19333 8080 18080 8888 18888 8333
