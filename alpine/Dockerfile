# Image version
ARG ALPINE_IMAGE_VERSION="3.24.1"
ARG ALPINE_IMAGE_DIGEST="sha256:28bd5fe8b56d1bd048e5babf5b10710ebe0bae67db86916198a6eec434943f8b"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/alpine:${ALPINE_IMAGE_VERSION}@${ALPINE_IMAGE_DIGEST}

#
# bash
#
ARG BASH_VERSION="5.3"
RUN set -exu \
    && apk add --no-cache \
    bash~=${BASH_VERSION}
SHELL ["/bin/bash", "--login", "-c"]

#
# kubectl
#
ARG KUBECTL_VERSION="1.36"
RUN set -exu \
    && apk add --no-cache \
    kubectl~=${KUBECTL_VERSION}

#
# openssl
#
ARG OPENSSL_VERSION="3.5"
RUN set -exu \
    && apk add --no-cache \
    openssl~=${OPENSSL_VERSION}

#
# ca-certificates
#
ARG CA_CERTIFICATES_VERSION="20261020"
RUN set -exu \
    && apk add --no-cache \
    ca-certificates~=${CA_CERTIFICATES_VERSION}
