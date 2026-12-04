# Backend

This directory contains multiple python packages.

* [API: The Loom REST api](./api/README.md)
* [Crawler: Watches locations and schedules files for processing](./crawler/README.md)
* [Worker: Processes files](./worker/README.md)
* [Common: shared logic and is used by the other packages of `backend/`](./common/README.md)
* [Client: the generated Python API client, served by the API for `pip install`](./generated/client/README.md)

## Install dependencies

The dependencies on the individual packages are managed with [Poetry](https://python-poetry.org/).

To add a package, call `poetry add some_package` in the directory of the package (e.g. backend/api).

This will install the package in the virtual environment, add it to the `pyproject.toml`
file and update the `poetry.lock` file.

**IMPORTANT:** _When adding dependencies to `common`, it is required to call `poetry lock`
in all the other packages that depend on `common`. The devenv utility: `poetry-lock`
updates all lock files in all packages._

### The root manifest stales the `integrationtest` lock too

The repository root carries a dev-only `pyproject.toml` that references every backend package as a
path dependency, so IDE tooling can see across packages. `integrationtest` in turn takes the root
project as a path dependency, so its lock carries the root manifest too: one edit to the root
manifest stales the root lock and `integrationtest`'s.

The `poetry-check_root` and `poetry-check_root-integrationtest` git hooks check one project each,
both fire on the root manifest, and fail the commit if either has drifted. `poetry-lock` is the
fix. `poetry install` refuses to run against a stale lock, so committing one breaks `devenv` for
everyone.

`poetry-lock` discovers projects by walking every tracked `pyproject.toml`, so a newly added
package is locked without editing a list — `backend/common` first, the root project last, the rest
in between. That includes the appliance packages under `nixos/`; `nixos/README.md` says why their
locks do not govern what an image ships.

`backend/generated/client` is the one project it skips, by name. It is published rather than
deployed, so what this checkout happens to resolve is not what anybody installing the wheel gets —
and the lock could not be kept honest anyway, since `generate-python-api` rewrites the manifest and
the resolution moves whenever an upstream release lands, which would fail the `generate_python_api`
job on somebody else's change.

## Testing and linting

All Python code in the backend needs to pass the unit and lint tests performed by the CI/CD pipeline.
It is recommended run those checks locally first to avoid unnecessary commits.

Unit tests can be run locally by using the `backend-test` devenv script.
