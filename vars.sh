#!/usr/bin/env bash
# shellcheck disable=SC2034
set -eou pipefail

# Minimum resources required to deploy Loom.
# See README.md "Minimum Deployment Resources".
LOOM_MIN_CPU="8"
LOOM_MIN_MEMORY="25Gi"
LOOM_MIN_GPU="1"

# The vendored chart of each third-party component, and the tag cicd/skaffold
# publishes its images under.
#
# The image version is a second spelling of what the component's Dockerfiles
# pin: the build arg skaffold passes is named IMAGE_VERSION and reaches none of
# their `ARG <NAME>_IMAGE_VERSION`, so renovate moves the Dockerfile and leaves
# this behind. cicd/check_image_versions.sh asserts the two agree, as a git hook
# on either file -- the same arrangement cicd/check_ollama_models.sh has.
TRAEFIK_HELM_VERSION="42.4.3"
TRAEFIK_IMAGE_VERSION="v3.7.20"

KEDA_HELM_VERSION="2.20.1"
KEDA_IMAGE_VERSION="2.20.2"

NAMESPACE="loom"

# The domain and every name under it, read out of the chart rather than
# restated here. `hostnames` in charts/values.yaml is what the pre-install Job
# names in the certificate's subjectAltName, and cicd/check_chart_hostnames.sh
# holds that list to the hosts the chart routes by name. A copy in this
# file would be a third statement of the same set with nothing checking it, and
# the failure it invites is quiet: a host in /etc/hosts that the certificate
# does not cover resolves fine and fails TLS verification.
#
# Resolved relative to this file rather than to the caller: vars.sh is sourced
# from several working directories, and a checkout carries the values file that
# belongs to it.
LOOM_VALUES_FILE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/charts/values.yaml"

if ! command -v yq > /dev/null; then
    echo >&2 "[!] Error: yq is needed to read the hostnames out of"
    echo >&2 "    ${LOOM_VALUES_FILE}"
    exit 1
fi

if [[ ! -r "${LOOM_VALUES_FILE}" ]]; then
    echo >&2 "[!] Error: ${LOOM_VALUES_FILE} is not readable. vars.sh takes the"
    echo >&2 "    domain and the host list from the chart next to it."
    exit 1
fi

LOOM_DOMAIN="$(yq --raw-output '.domain' "${LOOM_VALUES_FILE}")"

# The chat model the appliance console pins itself to (nixos/console.nix's
# loom-chat, via cicd/build_appliance_image.sh). Read out of the chart for the
# same reason the hostnames above are: it is not a free choice, and a second
# literal is a second thing to keep in step with nothing checking it.
#
# It has to be the chat model the workers use. An air-gapped box only ever has
# the models baked into the ollama image -- the production target of
# ollama/Dockerfile.models pulls `_llmDefaults.model`, the embedding model and
# the `llm_system_one` decision model -- so pointing the console anywhere else
# gives a pane that cannot answer.
#
# Naming one of the others that *is* present would be worse than useless: the
# decision model answers no chat, and asking for it would put a second chat-sized
# load against a card already holding the workers' one. The chat model and the
# decision model are co-resident by design during indexing (see the Ollama
# section of Documentation/installation.md); a third load is not.
#
# That Dockerfile states its model list as a literal `ARG LLM_MODELS`, so the
# agreement is not structural. cicd/check_ollama_models.sh asserts it, as a git
# hook on either file -- the same arrangement cicd/check_chart_hostnames.sh has.
LOOM_CHAT_MODEL="$(yq --raw-output '._llmDefaults.model' "${LOOM_VALUES_FILE}")"

# The address the minikube node has to come up on. up.sh pins the node to it
# with `minikube start --static-ip` and asserts it afterwards; the appliance
# build bakes the same value into /etc/hosts and into the DNAT chain that fronts
# the box.
#
# Read out of the chart because `kubernetes.api` is what
# charts/templates/common/networkpolicy.yaml renders into the `-allow-k8s-api`
# ipBlock, and that policy is matched after kube-proxy has rewritten
# 10.96.0.1:443 to the node. The node address is therefore already stated in the
# policy literally, and a second statement of it here would be a way for a
# cluster and its own egress rules to disagree -- which costs every pod in the
# namespace its API server, silently, because Calico drops rather than rejects.
LOOM_MINIKUBE_IP="$(yq --raw-output '.kubernetes.api' "${LOOM_VALUES_FILE}")"

# Both halves of `hostnames`: they differ in how they are served -- `extra` has
# no route naming it and is told apart by entrypoint -- but not in how they are
# named, so both need a hosts entry. Read, then sorted, in two steps rather than
# a pipeline, so `set -e` still sees yq fail.
#
# `portal` is the exception, and the one entry nothing serves at all: it is in
# `hostnames.extra` only so the pre-install Job puts it in the certificate's
# subjectAltName, for the appliance's own nginx. So every non-appliance `up`
# writes a hosts entry for a name Traefik has no router for, which is harmless
# and is the one case the paragraph above does not describe.
#
# Sorted, so the list is a set rather than an order somebody has to maintain.
# Nothing depends on the order.
LOOM_HOSTS_RAW="$(yq --raw-output '.hostnames.ingress[], .hostnames.extra[]' "${LOOM_VALUES_FILE}")"
LOOM_HOSTS_RAW="$(sort --unique <<< "${LOOM_HOSTS_RAW}")"

# An absent key leaves yq successful and empty, and a Loom whose hosts nothing
# resolves is worth failing on here rather than at the first curl.
if [[ -z "${LOOM_DOMAIN}" || "${LOOM_DOMAIN}" == "null" || -z "${LOOM_HOSTS_RAW}" ]]; then
    echo >&2 "[!] Error: could not read 'domain' and 'hostnames' from"
    echo >&2 "    ${LOOM_VALUES_FILE}"
    exit 1
fi

# Same check, separately, because this one is only read by the appliance build
# and the failure it produces there is a console pane that cannot answer rather
# than anything that looks like a missing chart value.
if [[ -z "${LOOM_CHAT_MODEL}" || "${LOOM_CHAT_MODEL}" == "null" ]]; then
    echo >&2 "[!] Error: could not read '_llmDefaults.model' from"
    echo >&2 "    ${LOOM_VALUES_FILE}"
    exit 1
fi

# Again separately, because an empty value does not look like a missing chart
# value where it lands: it starts minikube with an empty --static-ip and renders
# an ipBlock of `/32`.
if [[ -z "${LOOM_MINIKUBE_IP}" || "${LOOM_MINIKUBE_IP}" == "null" ]]; then
    echo >&2 "[!] Error: could not read 'kubernetes.api' from"
    echo >&2 "    ${LOOM_VALUES_FILE}"
    exit 1
fi

mapfile -t LOOM_HOSTS <<< "${LOOM_HOSTS_RAW}"
unset LOOM_HOSTS_RAW

LOOM_HOSTS_FQDN=()
for h in "${LOOM_HOSTS[@]}"; do
    LOOM_HOSTS_FQDN+=("${h}.${LOOM_DOMAIN}")
done
