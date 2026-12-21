# Image version
#
# The worker converts spreadsheets with the LibreOffice route's `singlePageSheets`
# form field, which Gotenberg 9 renames to `singlePage` and which Gotenberg drops
# silently when it does not recognise it. A bump to 9 therefore has to move
# backend/worker to gotenberg-client >= 1.0 and rename the call in
# worker/index_file/tasks/render.py in the same change, or spreadsheets quietly go
# back to being cut into column strips.
ARG GOTENBERG_IMAGE_VERSION="8.40.0"
# Manifest-list digest, not a per-platform one, so it resolves per architecture.
ARG GOTENBERG_IMAGE_DIGEST="sha256:53073e798c8ef39ea2187e44cb67bab77894ea2509100b94c4fe3b461f7b2996"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/gotenberg/gotenberg:${GOTENBERG_IMAGE_VERSION}@${GOTENBERG_IMAGE_DIGEST}
