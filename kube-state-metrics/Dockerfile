# Image version
ARG KUBE_STATE_METRICS_IMAGE_VERSION="v2.20.0"
ARG KUBE_STATE_METRICS_IMAGE_DIGEST="sha256:42cfe3723a5f058171c627537fb57a3ea0f26e4380fa18555a95cb1a1b4cfc5b"

# We can not pull this through CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX
# as this is not hosted on dockerhub
FROM registry.k8s.io/kube-state-metrics/kube-state-metrics:${KUBE_STATE_METRICS_IMAGE_VERSION}@${KUBE_STATE_METRICS_IMAGE_DIGEST}
