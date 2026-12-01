# Image version
ARG ELASTICSEARCH_IMAGE_VERSION="9.5.1"
ARG ELASTICSEARCH_IMAGE_DIGEST="sha256:9656a9ca03f822c89d7523dbbfa84b096958b5723d49678e85889d9c6a6bff3f"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/elasticsearch:${ELASTICSEARCH_IMAGE_VERSION}@${ELASTICSEARCH_IMAGE_DIGEST}

RUN set -exu \
  && bin/elasticsearch-plugin install \
  analysis-icu \
  analysis-smartcn \
  analysis-ukrainian \
  analysis-stempel

# Remove default configurations so that we can overwrite them
# with configmaps
RUN set -exu \
  && rm -rf "/usr/share/elasticsearch/config/elasticsearch.yml"

EXPOSE 9200
EXPOSE 9300
