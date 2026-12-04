# The Python client

Loom generates a typed Python client from the API's own OpenAPI schema, the same way it generates
the TypeScript client the frontend uses. The sources are committed under
`backend/generated/client/` and the built wheel ships inside the API image, which serves it — and
every wheel it needs — as a package index of its own. A machine that can reach a deployment can
install the client from it.

## Installing it

The API serves a [PEP 503](https://peps.python.org/pep-0503/) simple repository at `/simple`:

```bash
pip install --index-url https://api.<domain>/simple loom-client
```

`<domain>` is the deployment's domain — `loom` for a local `up`, whatever `domain` in
`charts/values.yaml` says otherwise.

`--index-url` rather than a bare URL, because pip resolves a URL as a link to one archive: it would
install the client and then go to PyPI for its dependencies — everything under `dependencies` in
`backend/generated/client/pyproject.toml`, and their own — which is the one thing the deployments
this exists for cannot do. The index answers for all of them, so nothing but the deployment is
contacted.

Add `--index-url` to a `requirements.txt` or a `pip.conf` if you would rather not repeat it. The
client is not on PyPI and the name is not reserved there, so do not configure the deployment as an
`--extra-index-url` beside PyPI: pip merges the candidates from every index it is given and takes
the highest version wherever it came from, so whoever registers `loom-client` on PyPI outranks the
deployment for every install after that.

### The deployment's certificate

A Loom deployment serves a self-signed certificate, so pip needs the trust anchor
`generate-client-certificate` exports, the same `loom-server-ca.pem` a browser or `curl` is given
(see [Mutual TLS and client certificates](installation.md#mutual-tls-and-client-certificates)):

```bash
pip install --cert certs/loom-server-ca.pem --index-url https://api.<domain>/simple loom-client
```

On a deployment with `certificate.requireClientCert`, Traefik refuses the handshake unless a client
certificate is presented, and pip reports that as an opaque SSL error rather than as a missing
identity. pip wants the certificate and its key **in one PEM file**, which is a file
`generate-client-certificate` does not write, so concatenate the pair it does:

```bash
cat certs/alice.crt certs/alice.key > certs/alice.pem
pip install \
    --cert certs/loom-server-ca.pem \
    --client-cert certs/alice.pem \
    --index-url https://api.<domain>/simple \
    loom-client
```

## Using it

```python
from loom_client import ApiClient, Configuration
from loom_client.api import FilesApi

with ApiClient(Configuration(host="https://api.loom")) as api_client:
    files = FilesApi(api_client)
    # Every page of a search reads one index snapshot, so a search opens one first
    # and passes its id with each page.
    query = files.get_query_v1_files_query_post()
    hits = files.get_files_v1_files_get(
        query_id=query.query_id, search_string="invoice"
    )
```

A method is named after the route's OpenAPI operation id, which is FastAPI's default of the
endpoint function, its path and its verb — `get_files_v1_files_get` for `GET /v1/files`. The
deployment's own `/docs` lists them under that name.

`Configuration.host` must be passed explicitly. It defaults to `http://localhost` — the generator's
fallback, not a Loom default — so omitting it does not fail loudly, it sends every request to the
local machine. A Python process has no browser origin to derive a host from the way the TypeScript
client does.

The models are Pydantic, and they describe the API exactly — a field the API may answer `null` for
is typed `… | None`. See `backend/generated/client/README.md` for the rest.

## What the index carries, and what it does not

The wheelhouse is built while the API image is built. It holds the client's wheel, which is pure
Python, and a wheel of each of its dependencies — and those are not all pure Python: `pydantic`
carries a compiled `pydantic-core`, which publishes one wheel per interpreter version and no
version-independent one.

So the index is complete for a machine whose interpreter version and platform the image build
fetched wheels for:

- **Platform** — the platform the image was built for, which is the platform of the box running the
  deployment. Installing onto a different operating system or processor architecture needs PyPI.
- **Interpreter** — the CPython versions named by `PYTHON_CLIENT_VERSIONS` in
  `backend/api/Dockerfile`, which covers every version the client wheel's own `requires-python`
  admits. A version outside that set has no `pydantic-core` wheel here, and pip fails rather than
  silently building one from source.

Only the platform limit is reachable, then, and only where PyPI is unreachable too. A connected
machine on another platform takes the client from the deployment and the rest from PyPI by
downloading the wheel first and installing the file:

```bash
pip download --no-deps --index-url https://api.<domain>/simple loom-client
pip install loom_client-<version>-py3-none-any.whl
```

Two steps rather than a second index, for the reason above: a `loom-client` published to PyPI by
anyone at all would outrank the deployment's. Naming the file pins the client's provenance to the
deployment and leaves only its dependencies to PyPI.

## Regenerating it

```bash
generate-python-api
```

It renders the API's OpenAPI schema, runs the `openapi-generator-cli` pinned in `openapitools.json`
over it, and writes `backend/generated/client/`. The committed result is what the image build
packages, so a change to the API's routes or models is not in the client until this has run — and
the `generate_python_api` CI job regenerates and fails the pipeline if the tree it produced differs
from the committed one.

The version the client reports is the chart version in `charts/Chart.yaml`, which is the version the
API answers with on `/v1/about`. A client whose version differs from a deployment's was generated
against a different release.

Everything under `backend/generated/client/` is generated except `README.md` and
`.openapi-generator-ignore` — the two files the generator is told to leave alone, and the two that
survive the regeneration, because the list of what not to write is in one of them. Editing anything
else by hand lasts until the next run.

That same split is what `backend/generated/.gitattributes` marks: everything generated carries
GitLab's `gitlab-generated` attribute and is collapsed in a merge request diff, the two hand-written
files are excluded from it and stay expanded for review.

### The schema the generator reads

`/openapi.json` serves the schema FastAPI builds, unmodified. The TypeScript generator cannot handle
the `anyOf: [{…}, {"type": "null"}]` that OpenAPI represents an optional field with, so
`generate-frontend-api` passes `--flatten-nullable-anyof` to `cicd/generate_openapi_schema.py` and
collapses it there. That rewrite is lossy — it makes an optional field indistinguishable from a
required one — and applying it to everything would hand the Python client the defect a typed client
exists to prevent, so it reaches the TypeScript generator and nothing else.
