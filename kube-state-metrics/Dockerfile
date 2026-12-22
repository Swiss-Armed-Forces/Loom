# Image version
ARG KUBE_STATE_METRICS_IMAGE_VERSION="v2.21.0"
ARG KUBE_STATE_METRICS_IMAGE_DIGEST="sha256:f087de8d12aa88c73469aaec9e72371c299bab95ee662144ba7a31ce848b0b47"

# We can not pull this through CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX
# as this is not hosted on dockerhub
FROM registry.k8s.io/kube-state-metrics/kube-state-metrics:${KUBE_STATE_METRICS_IMAGE_VERSION}@${KUBE_STATE_METRICS_IMAGE_DIGEST}
