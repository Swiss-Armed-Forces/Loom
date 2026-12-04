#!/usr/bin/env bash
#
# Builds the wheelhouse the API serves as a PEP 503 index on /simple: a wheel of the
# generated Python client, and a wheel of everything it imports.
#
# Runs once while building backend/api/Dockerfile. The client is pure Python and
# resolves to one `py3-none-any` wheel, but its dependency tree is not: pydantic-core
# ships a compiled wheel per interpreter version, with no abi3 wheel to stand in for
# the others. So the dependencies are fetched once per interpreter version an installing
# machine may be running, and all of them are served together -- pip picks the one that
# fits. The platform is this image's, which is the platform of the deployment serving
# the index.
#
# The dependency list is never restated here. Each `pip download` resolves it from the
# client wheel built in the first step, so a regenerated client whose requirements moved
# is followed without touching this script.
set -euo pipefail

#
# Vars
#
# Passed by the Dockerfile from its ARGs, and checked below rather than defaulted: a
# missing one means the Dockerfile and this script have drifted apart.
PROJECT_DIR=""
WHEELHOUSE_DIR=""
PYTHON_VERSIONS=""

#
# Usage
#
usage(){
    echo "usage: ${0} --project-dir DIR \\"
    echo "           --wheelhouse-dir DIR \\"
    echo "           --python-versions VERSIONS"
    echo "  --project-dir DIR          the client project to build, e.g. '/code/client'"
    echo "  --wheelhouse-dir DIR       where to write the wheels"
    echo "  --python-versions VERSIONS space separated interpreter versions to fetch"
    echo "                             binary dependencies for, e.g. '3.11 3.12'"
    echo "  -h|--help                  show this help"
}

#
# Argument parsing
#
while [[ $# -gt 0 ]]; do
    case "${1}" in
        --project-dir)
            shift
            PROJECT_DIR="${1?Missing DIR}"
            shift
        ;;
        --wheelhouse-dir)
            shift
            WHEELHOUSE_DIR="${1?Missing DIR}"
            shift
        ;;
        --python-versions)
            shift
            PYTHON_VERSIONS="${1?Missing VERSIONS}"
            shift
        ;;
        -h|--help)
            usage
            exit 0
        ;;
        *)
            echo >&2 "[!] Error: unknown argument: ${1}"
            usage >&2
            exit 1
        ;;
    esac
done

: "${PROJECT_DIR:?--project-dir is required}"
: "${WHEELHOUSE_DIR:?--wheelhouse-dir is required}"
: "${PYTHON_VERSIONS:?--python-versions is required}"

#
# Main
#
echo "[*] Building the client wheel from ${PROJECT_DIR}"
pip wheel \
    --no-cache-dir \
    --no-deps \
    --wheel-dir "${WHEELHOUSE_DIR}" \
    "${PROJECT_DIR}"

# `nullglob` so that no match is an empty array rather than the literal pattern,
# which the count below would read as one wheel and carry into `pip download`.
shopt -s nullglob
CLIENT_WHEELS=("${WHEELHOUSE_DIR}"/*.whl)
shopt -u nullglob
if [[ ${#CLIENT_WHEELS[@]} -ne 1 ]]; then
    echo >&2 "[!] Error: expected exactly one client wheel, got ${#CLIENT_WHEELS[@]}: ${CLIENT_WHEELS[*]-none}"
    exit 1
fi
CLIENT_WHEEL="${CLIENT_WHEELS[0]}"

# `--only-binary=:all:` because `--python-version` can only be honoured by a wheel:
# a source distribution would be built against the interpreter running pip. A
# dependency with no wheel for one of these versions fails the build, which is the
# right outcome -- the alternative is an index that is quietly missing a package on
# the one machine that cannot go and get it.
for python_version in ${PYTHON_VERSIONS}; do
    echo "[*] Fetching dependencies for CPython ${python_version}"
    pip download \
        --no-cache-dir \
        --only-binary=:all: \
        --implementation cp \
        --python-version "${python_version}" \
        --dest "${WHEELHOUSE_DIR}" \
        "${CLIENT_WHEEL}"
done

echo "[*] Wheelhouse contents:"
ls -1 "${WHEELHOUSE_DIR}"
