import hashlib
from pathlib import Path
from typing import Generator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.api import init_api
from api.routers.python_client import get_wheelhouse_path

WHEEL_NAME = "loom_client-1.5.1-py3-none-any.whl"
WHEEL_CONTENT = b"not really a zip file"

# pydantic-core ships one compiled wheel per interpreter version and no abi3 wheel,
# so a real wheelhouse holds one of these per version in PYTHON_CLIENT_VERSIONS, all
# under the single project pip asks for.
PYDANTIC_CORE_WHEELS = [
    f"pydantic_core-2.33.2-cp{tag}-cp{tag}-manylinux_2_17_x86_64.whl"
    for tag in ("311", "312", "313", "314")
]


def _api_serving(wheelhouse: Path) -> FastAPI:
    api = init_api(collect_metrics=False)
    api.dependency_overrides[get_wheelhouse_path] = lambda: wheelhouse
    return api


@pytest.fixture(name="wheelhouse")
def fixture_wheelhouse(tmp_path: Path) -> Path:
    (tmp_path / WHEEL_NAME).write_bytes(WHEEL_CONTENT)
    (tmp_path / "urllib3-2.8.0-py3-none-any.whl").write_bytes(b"urllib3")
    for wheel in PYDANTIC_CORE_WHEELS:
        (tmp_path / wheel).write_bytes(wheel.encode())
    return tmp_path


@pytest.fixture(name="index_client")
def fixture_index_client(wheelhouse: Path) -> Generator[TestClient, None, None]:
    with TestClient(_api_serving(wheelhouse)) as test_client:
        yield test_client


def test_project_index_lists_normalized_project_names(index_client: TestClient):
    """Pip asks for the normalized name, not the one in the wheel's file name."""
    response = index_client.get("/simple/")

    response.raise_for_status()
    assert 'href="loom-client/"' in response.text
    assert 'href="urllib3/"' in response.text
    assert 'href="pydantic-core/"' in response.text


def test_distribution_index_carries_the_hash_pip_verifies(index_client: TestClient):
    """A wrong digest fails the install after the download, with nothing to point at."""
    digest = hashlib.sha256(WHEEL_CONTENT).hexdigest()

    response = index_client.get("/simple/loom-client/")

    response.raise_for_status()
    assert f'href="{WHEEL_NAME}#sha256={digest}"' in response.text


def test_every_interpreters_wheel_is_listed_for_one_project(index_client: TestClient):
    """A project is a list of wheels, not one wheel.

    Serving only the first would leave every interpreter but one unable to install from
    the index, on the boxes that cannot go anywhere else for the rest.
    """
    response = index_client.get("/simple/pydantic-core/")

    response.raise_for_status()
    for wheel in PYDANTIC_CORE_WHEELS:
        assert f'href="{wheel}#sha256=' in response.text


def test_distribution_index_accepts_the_unnormalized_name(index_client: TestClient):
    response = index_client.get("/simple/loom_client/")

    response.raise_for_status()
    assert WHEEL_NAME in response.text


def test_a_file_without_a_version_is_not_a_distribution(
    index_client: TestClient, wheelhouse: Path
):
    """A name with no hyphen has no version to serve it under."""
    (wheelhouse / "notawheel.whl").write_bytes(b"no version in this name")

    response = index_client.get("/simple/")

    response.raise_for_status()
    assert "notawheel" not in response.text


def test_wheel_is_served(index_client: TestClient):
    response = index_client.get(f"/simple/loom-client/{WHEEL_NAME}")

    response.raise_for_status()
    assert response.content == WHEEL_CONTENT


def test_a_file_name_that_is_not_in_the_listing_is_not_served(
    index_client: TestClient, wheelhouse: Path
):
    """The file name is matched against the listing rather than joined onto a path."""
    (wheelhouse / "secret.whl").write_bytes(b"not a listed distribution")

    response = index_client.get("/simple/loom-client/secret.whl")

    assert response.status_code == 404
    # The handler's 404, not the router's: the request reached the matching.
    assert response.json()["detail"] == "No such distribution: secret.whl"


def test_a_wheel_of_another_project_is_not_served(index_client: TestClient):
    """The project in the path has to be the wheel's own, not merely a known one."""
    response = index_client.get(f"/simple/urllib3/{WHEEL_NAME}")

    assert response.status_code == 404
    assert response.json()["detail"] == f"No such distribution: {WHEEL_NAME}"


def test_unknown_project_is_not_found(index_client: TestClient):
    response = index_client.get("/simple/requests/")

    assert response.status_code == 404


def test_a_missing_wheelhouse_is_an_empty_index(tmp_path: Path):
    """Outside a container the image build has written nothing to serve."""
    with TestClient(_api_serving(tmp_path / "absent")) as test_client:
        response = test_client.get("/simple/")

    response.raise_for_status()
    assert "<a href=" not in response.text
