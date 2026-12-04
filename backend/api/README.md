# Loom API

## The Python client it serves

The image build packages the generated Python client in
[`../generated/client`](../generated/client/README.md) into a wheelhouse, and
`api/routers/python_client.py` serves it on `/simple` as a PEP 503 package index —
the only index an air-gapped deployment can offer. `docker/build-wheelhouse.sh` is what builds it.
See [Documentation/python-client.md](../../Documentation/python-client.md).

## References

- [Self-hosted Swagger static assets](static/README.md)
