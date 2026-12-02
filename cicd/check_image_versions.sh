#!/usr/bin/env bash
#
# Asserts that the version a third-party image is tagged with is the version it
# contains.
#
# The two are decided in different files. `cicd/skaffold` reads
# `<COMPONENT>_IMAGE_VERSION` out of vars.sh and hands it to the component's
# skaffold.yaml as `IMAGE_VERSION`, which is both the tag every artifact is
# published under and the `image.tag` the vendored chart is deployed with. What
# the image holds comes from the component's Dockerfiles, each of which pins its
# upstream base with an `ARG <NAME>_IMAGE_VERSION` and a digest. The build arg
# skaffold passes is named `IMAGE_VERSION` and reaches none of those ARGs, so
# nothing makes the two agree.
#
# Only one side moves on its own: renovate's dockerfile manager rewrites the ARG
# and the digest together and has no view of vars.sh. The result is an image
# whose tag names a version it does not contain, repeated by everything
# downstream -- the registry, the SBOM, `kubectl describe`, a release note.
#
# For traefik it is no longer only a mislabel. Chart 42.x derives
# `traefik.proxyVersion` from `image.tag` and refuses to render a version
# outside its `proxy-min-version`/`proxy-max-version` annotations, so a vars.sh
# left behind fails the deploy rather than mislabelling it.
#
# Every `ARG *_IMAGE_VERSION` in the component's directory is held to the one
# value, because skaffold.yaml tags every artifact it builds there with it: keda
# publishes the operator and the metrics apiserver under a single
# `KEDA_IMAGE_VERSION`, so a disagreement between those two Dockerfiles is the
# same mislabel.
#
# Needs no cluster and no network: it is one sed per file.
set -eou pipefail

CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VARS_FILE="${CONTEXT_DIR}/vars.sh"

# Read rather than sourced, so that both sides of the comparison are read the
# same way and the check keeps working in a checkout where `yq` -- which vars.sh
# needs for the hostnames, and this does not -- is missing.
ARG_PATTERN='s/^ARG ([A-Z0-9_]+_IMAGE_VERSION)="?([^"]*)"?$/\1 \2/p'

components=()
versions=()
while read -r name version; do
    components+=("${name}")
    versions+=("${version}")
done < <(
    sed --quiet --regexp-extended \
        's/^([A-Z0-9_]+)_IMAGE_VERSION="?([^"]*)"?$/\1 \2/p' "${VARS_FILE}"
)

if [[ "${#components[@]}" -eq 0 ]]; then
    echo >&2 "[!] Error: ${VARS_FILE} declares no <COMPONENT>_IMAGE_VERSION."
    echo >&2 "[!] If the components stopped being tagged that way, this check needs"
    echo >&2 "[!] rewriting rather than deleting -- see the header."
    exit 1
fi

failed=0

for index in "${!components[@]}"; do
    component_upper="${components[${index}]}"
    want="${versions[${index}]}"
    component="${component_upper,,}"
    component_dir="${CONTEXT_DIR}/${component}"

    if [[ -z "${want}" ]]; then
        echo >&2 "[!] Error: ${component_upper}_IMAGE_VERSION in ${VARS_FILE} is empty,"
        echo >&2 "[!] which would publish ${component} under an empty tag."
        exit 1
    fi

    # cicd/skaffold resolves the directory from the component name the same way,
    # so a name with no directory beside it is a component it cannot build.
    if [[ ! -d "${component_dir}" ]]; then
        echo >&2 "[!] Error: ${VARS_FILE} declares ${component_upper}_IMAGE_VERSION, but"
        echo >&2 "[!] there is no ${component}/ directory for cicd/skaffold to build."
        exit 1
    fi

    dockerfiles=("${component_dir}"/Dockerfile*)
    if [[ ! -e "${dockerfiles[0]}" ]]; then
        echo >&2 "[!] Error: ${component}/ holds no Dockerfile, so nothing states which"
        echo >&2 "[!] version ${component_upper}_IMAGE_VERSION=${want} is tagging."
        exit 1
    fi

    for dockerfile in "${dockerfiles[@]}"; do
        relative="${dockerfile#"${CONTEXT_DIR}/"}"
        pinned=0

        while read -r arg have; do
            pinned=1
            if [[ "${have}" != "${want}" ]]; then
                echo >&2 "[!] Error: the version ${component} is tagged with is not the one it"
                echo >&2 "[!] contains."
                echo >&2 "[!]   built:  ${relative} ${arg}=${have}"
                echo >&2 "[!]   tagged: vars.sh ${component_upper}_IMAGE_VERSION=${want}"
                failed=1
            fi
        done < <(sed --quiet --regexp-extended "${ARG_PATTERN}" "${dockerfile}")

        if [[ "${pinned}" -eq 0 ]]; then
            echo >&2 "[!] Error: ${relative} pins no 'ARG <NAME>_IMAGE_VERSION', so its base"
            echo >&2 "[!] image is not comparable with vars.sh. If it stopped pinning one,"
            echo >&2 "[!] this check needs rewriting rather than deleting -- see the header."
            exit 1
        fi
    done
done

if [[ "${failed}" -ne 0 ]]; then
    echo >&2 "[!] Bump the vars.sh value to match the Dockerfile: the Dockerfile and its"
    echo >&2 "[!] digest decide what is built, and vars.sh only names it."
    exit 1
fi

echo "[*] Every vars.sh <COMPONENT>_IMAGE_VERSION matches the version its Dockerfiles build."
