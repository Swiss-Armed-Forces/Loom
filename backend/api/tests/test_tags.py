from uuid import uuid4

from common.dependencies import get_file_repository, get_task_scheduling_service
from common.file.file_repository import File, FilePurePath
from common.services.lazybytes_service import LazyBytes
from common.services.query_builder import QueryParameters
from fastapi.testclient import TestClient

from api.routers.tags import AddTagsByQueryRequest, RemoveTagsByQueryRequest

ENDPOINT = "/v1/files/tags"


def test_add_tags(client: TestClient):
    set_tag_request = AddTagsByQueryRequest(
        tags=["test"],
        query=QueryParameters(query_id="0123456789", search_string="*"),
    )

    get_file_repository().get_generator_by_query.return_value = [
        File(
            full_name=FilePurePath("/path/to/file.txt"),
            storage_data=LazyBytes(service_id=str(uuid4())),
            source="test",
            sha256="",
            size=0,
        )
    ]

    response = client.post(ENDPOINT, json=set_tag_request.model_dump())

    assert response.status_code == 202
    get_task_scheduling_service().dispatch_add_tags_to_files.assert_called_once_with(
        query=set_tag_request.query, tags=set_tag_request.tags
    )


def test_remove_tags_by_query(client: TestClient):
    remove_tag_request = RemoveTagsByQueryRequest(
        tags=["test"],
        query=QueryParameters(query_id="0123456789", search_string="*"),
    )

    response = client.post(f"{ENDPOINT}/remove", json=remove_tag_request.model_dump())

    assert response.status_code == 202
    scheduling_service = get_task_scheduling_service()
    scheduling_service.dispatch_remove_tags_from_files.assert_called_once_with(
        query=remove_tag_request.query, tags=remove_tag_request.tags
    )
    # The query-scoped removal must not reach the global sweep, which would take the
    # tag off the files the query does not cover.
    scheduling_service.dispatch_remove_tag.assert_not_called()


def test_remove_tags_rejects_an_empty_tag_list(client: TestClient):
    """An empty list is a full scan of the match set that removes nothing."""
    response = client.post(
        f"{ENDPOINT}/remove", json={"tags": [], "query": {"search_string": "*"}}
    )

    assert response.status_code == 422


def test_delete_tags(client: TestClient):
    tag = "test"

    get_file_repository().get_generator_by_query.return_value = [
        File(
            full_name=FilePurePath("/path/to/file.txt"),
            storage_data=LazyBytes(service_id=str(uuid4())),
            source="test",
            sha256="",
            size=0,
        )
    ]

    response = client.delete(f"{ENDPOINT}/{tag}")

    assert response.status_code == 202
    get_task_scheduling_service().dispatch_remove_tag.assert_called_once_with(tag=tag)


def test_get_tags(client: TestClient):
    response = client.get(f"{ENDPOINT}")
    assert response.status_code == 200
    get_file_repository().get_all_tags.assert_called_once_with()
