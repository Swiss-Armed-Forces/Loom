# Image version
ARG ELASTICSEARCH_IMAGE_VERSION="9.6.0"
ARG ELASTICSEARCH_IMAGE_DIGEST="sha256:48b1ab981c4d6b5589eece05dcb26269fd4957105adcfadfca07a2c54b3f5b68"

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
