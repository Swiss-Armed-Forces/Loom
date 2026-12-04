# Image version
ARG PYTHON_BUILDER_IMAGE_VERSION="3.14.8-bookworm"
ARG PYTHON_BUILDER_IMAGE_DIGEST="sha256:b3c121f5b6b446c964c6ea924d9a099e259b29d7b56df82729e33572a31eadcc"
ARG PYTHON_IMAGE_VERSION="3.14.8-slim-bookworm"
ARG PYTHON_IMAGE_DIGEST="sha256:c8137f4c460908c8763f281c8f22c431eb5c538514ba9553fc3a89c06b7cfb88"

ARG DOCKER_REGISTRY="docker.io"
FROM ${DOCKER_REGISTRY}/python:${PYTHON_BUILDER_IMAGE_VERSION}@${PYTHON_BUILDER_IMAGE_DIGEST} AS builder-base

ARG POETRY_VERSION="2.3.1"
RUN set -exu \
    && pip install --no-cache-dir poetry==${POETRY_VERSION}

ENV POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=1 \
    POETRY_VIRTUALENVS_CREATE=1

COPY common/pyproject.toml common/poetry.lock common/README.md /code/common/
COPY api/pyproject.toml api/poetry.lock api/README.md /code/api/
WORKDIR /code/api

FROM builder-base AS builder-dev
# Install dependencies only (not the project itself or directory deps):
# --no-root: we don't need to install our source, we'll copy that to the image later
# --no-directory: we reference common as directory dependency - don't make poetry check for that
# poetry is run twice to support Docker layer caching - this way we don't always have to
# re-install all internet dependencies when something in the source code changes
RUN set -exu \
    && poetry install --no-root --no-directory --no-cache
COPY common/ /code/common
COPY api/ /code/api
RUN set -exu \
    && poetry install --no-cache

# The generated Python client, plus a wheel of everything it imports. The API serves
# these as a PEP 503 index, which is the only package index an air-gapped deployment
# can reach: a client whose dependencies are not here is one that cannot be installed
# on the box it was built for. The wheels are built for this image's platform, which
# is the platform of the deployment serving them.
FROM builder-base AS builder-client
# The CPython versions an installing machine may be running. pydantic-core ships one
# compiled wheel per interpreter version and no abi3 wheel, so each version named here
# is one a `pip install` of the client can succeed on with no index but this one.
# The set covers every interpreter the client's own `requires-python` admits: a wheel
# whose metadata accepts an interpreter the index has no pydantic-core for resolves,
# then fails naming pydantic rather than the version.
ARG PYTHON_CLIENT_VERSIONS="3.9 3.10 3.11 3.12 3.13 3.14"
COPY generated/client/ /code/client
COPY api/docker/build-wheelhouse.sh /tmp/build-wheelhouse.sh
RUN set -exu \
    && /tmp/build-wheelhouse.sh \
        --project-dir /code/client \
        --wheelhouse-dir /wheelhouse \
        --python-versions "${PYTHON_CLIENT_VERSIONS}" \
    && rm /tmp/build-wheelhouse.sh

FROM builder-base AS builder-prod
# Install dependencies only (not the project itself or directory deps):
# --no-root: we don't need to install our source, we'll copy that to the image later
# --no-directory: we reference common as directory dependency - don't make poetry check for that
# poetry is run twice to support Docker layer caching - this way we don't always have to
# re-install all internet dependencies when something in the source code changest
RUN set -exu \
    && poetry install --no-root --no-directory --no-cache --without dev,test
COPY common/ /code/common
COPY api/ /code/api
RUN set -exu \
    && poetry install --no-cache --without dev,test

# The runtime image, used to just run the code provided its virtual environment
FROM ${DOCKER_REGISTRY}/python:${PYTHON_IMAGE_VERSION}@${PYTHON_IMAGE_DIGEST} AS runtime-base

# Set timezone
ENV TZ=UTC
RUN set -exu \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone

ENV BUILDER_VIRTUAL_ENV=/code/api/.venv \
    VIRTUAL_ENV=/code/.venv \
    PATH="/code/.venv/bin:$PATH"

# The wheelhouse first: it changes only when `backend/generated/client/` is regenerated, while
# the two source copies change on every pipeline that touches the backend. A layer
# below them would take a new digest with each of those, and be pushed and pulled
# again for an image that travels to an air-gapped box by hand.
COPY --from=builder-client /wheelhouse /code/api/wheelhouse
COPY common/ /code/common
COPY api/ /code/api
WORKDIR /code/api

FROM runtime-base AS dev
COPY --from=builder-dev ${BUILDER_VIRTUAL_ENV} ${VIRTUAL_ENV}
EXPOSE 4401
EXPOSE 8084
CMD ["python", "-Xfrozen_modules=off", "-m", "debugpy", "--listen", "127.0.0.1:4401", \
    "-m", "uvicorn", "main:app", \
    "--workers", "1", \
    "--log-level", "debug", \
    "--port", "8084", \
    "--host", "0.0.0.0", \
    "--reload", \
    "--reload-dir", "/code/common", \
    "--reload-dir", "/code/api" \
    ]

FROM runtime-base AS production
COPY --from=builder-prod ${BUILDER_VIRTUAL_ENV} ${VIRTUAL_ENV}
EXPOSE 8084
CMD ["python", \
    "-m", "uvicorn", "main:app", \
    "--workers", "4", \
    "--port", "8084", \
    "--host", "0.0.0.0" \
    ]
