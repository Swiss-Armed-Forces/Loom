# Loom Python client

`loom_client` is a typed Python client for the Loom REST API, generated from the API's
OpenAPI schema by `generate-python-api` and committed here. Everything under
`loom_client/` and `pyproject.toml` are generated; this file and
`.openapi-generator-ignore` are hand-written, and are the two the generator is told to
leave alone.

Do not edit the generated sources. A change to the API's routes or models is picked up by
running `generate-python-api`, and the `generate_python_api` CI job fails a pipeline whose
schema and client have drifted apart.

## Installing it

The client is not published to PyPI. Every Loom deployment serves it from its own API, as
a [PEP 503](https://peps.python.org/pep-0503/) simple index — see
[`Documentation/python-client.md`](../../../Documentation/python-client.md) for the install
commands, what the index carries on an air-gapped box, and the extra flag a
`--require-client-cert` deployment needs.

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

A method is named after the route's OpenAPI operation id, which is FastAPI's default of
the endpoint function, its path and its verb — `get_files_v1_files_get` for
`GET /v1/files`.

`Configuration.host` is the deployment's API host, and has to be passed. Its default is
the generator's `http://localhost` rather than a Loom one, so omitting it sends every
request to the local machine instead of failing: unlike the TypeScript client, which is
served by the deployment it talks to and derives its base path from the browser's
origin, a Python process has no origin to read.

## Versioning

The package version is the chart version of the release the client was generated against,
which is the same number the API reports on `/v1/about`. A client whose version differs
from the deployment's was generated against a different release.
