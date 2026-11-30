"""The /v1/files/tree endpoints: the folder tree's pages, its spine and its depth
limits.

Their own module rather than a section of ``test_files.py``: the tree is paged, ordered
and bounded by parameters no other file endpoint carries, and that is most of what there
is to assert about it.
"""

from unittest.mock import ANY

import pytest
from common.dependencies import get_file_repository
from common.file.file_repository import (
    FilePurePath,
    TreeDepthLimits,
    TreePageRequest,
    TreePathsNode,
    TreePathsResult,
)
from common.settings import TREE_PATH_MAX_ELEMENT_COUNT
from fastapi.testclient import TestClient

from api.models.tree_model import GetFilesTreeResponse, TreeDepthLimitsModel
from api.routers.files import TREE_CURSOR_MAX_LENGTH


def test_get_files_tree_returns_nodes_and_cursor(client: TestClient):
    node = TreePathsNode(
        full_path=FilePurePath("//source/folder"),
        file_count=5,
        file_id=None,
    )
    get_file_repository().get_full_paths_by_query.return_value = TreePathsResult(
        nodes=[node],
        next_page_cursor="//source/folder",
    )

    response = client.get(
        "/v1/files/tree",
        params={"query_id": "abc123", "node_path": "/"},
    )

    assert response.status_code == 200
    body = GetFilesTreeResponse.model_validate(response.json())
    assert len(body.nodes) == 1
    assert body.nodes[0].full_path == FilePurePath("//source/folder")
    assert body.nodes[0].file_count == 5
    assert body.nodes[0].file_id is None
    assert body.next_page_cursor == "//source/folder"
    get_file_repository().get_full_paths_by_query.assert_called_once_with(
        query=ANY,
        tree_node_directory_path="/",
        page=TreePageRequest(),
    )


def test_get_files_tree_carries_mime_fields_to_the_client(client: TestClient):
    """The tree's MIME fields must survive the TreePathsNode -> TreeNodeModel bridge.

    The two models are joined by model_validate(model_dump()), so a field added to one
    and not the other is dropped in silence rather than failing.
    """
    get_file_repository().get_full_paths_by_query.return_value = TreePathsResult(
        nodes=[
            TreePathsNode(
                full_path=FilePurePath("//source/report.pdf"),
                file_count=0,
                file_id="f1",
                mime_type="application/pdf",
                mime_type_group="application",
            ),
            TreePathsNode(
                full_path=FilePurePath("//source/folder"),
                file_count=2,
            ),
        ],
    )

    response = client.get(
        "/v1/files/tree",
        params={"query_id": "abc123", "node_path": "/"},
    )

    assert response.status_code == 200
    body = GetFilesTreeResponse.model_validate(response.json())
    leaf, directory = body.nodes
    assert leaf.mime_type == "application/pdf"
    assert leaf.mime_type_group == "application"
    assert directory.mime_type is None
    assert directory.mime_type_group is None


def test_get_files_tree_depth_limits_reports_both_axes(client: TestClient):
    """The folder view sizes its controls from this, so both axes must survive."""
    get_file_repository().get_tree_depth_limits.return_value = TreeDepthLimits(
        max_path_depth=4,
        max_extraction_depth=2,
    )

    response = client.get(
        "/v1/files/tree/depth_limits",
        params={"query_id": "abc123"},
    )

    assert response.status_code == 200
    body = TreeDepthLimitsModel.model_validate(response.json())
    assert body.max_path_depth == 4
    assert body.max_extraction_depth == 2


def test_get_files_tree_passes_after_cursor(client: TestClient):
    get_file_repository().get_full_paths_by_query.return_value = TreePathsResult(
        nodes=[],
        next_page_cursor=None,
    )

    response = client.get(
        "/v1/files/tree",
        params={
            "query_id": "abc123",
            "node_path": "//source",
            "after": "//source/z.pdf",
        },
    )

    assert response.status_code == 200
    body = GetFilesTreeResponse.model_validate(response.json())
    assert body.next_page_cursor is None
    get_file_repository().get_full_paths_by_query.assert_called_once_with(
        query=ANY,
        tree_node_directory_path="//source",
        page=TreePageRequest(after="//source/z.pdf"),
    )


def test_get_files_tree_passes_page_size_and_sort_direction(client: TestClient):
    get_file_repository().get_full_paths_by_query.return_value = TreePathsResult(
        nodes=[],
        next_page_cursor=None,
    )

    response = client.get(
        "/v1/files/tree",
        params={
            "query_id": "abc123",
            "node_path": "//source",
            "page_size": 25,
            "sort_direction": "desc",
        },
    )

    assert response.status_code == 200
    get_file_repository().get_full_paths_by_query.assert_called_once_with(
        query=ANY,
        tree_node_directory_path="//source",
        page=TreePageRequest(page_size=25, sort_direction="desc"),
    )


@pytest.mark.parametrize(
    "page_size",
    [0, 1, TREE_PATH_MAX_ELEMENT_COUNT, TREE_PATH_MAX_ELEMENT_COUNT + 1],
    ids=["below", "lowest", "highest", "above"],
)
def test_get_files_tree_accepts_any_page_size_and_leaves_the_bound_to_the_repository(
    client: TestClient, page_size: int
):
    """Any page size is accepted, whatever the aggregation's ceiling is.

    The folder panel picks this from a slider whose ceiling is its own, so a size past
    the aggregation's has to cost a shorter page rather than 422 every request the panel
    makes - including the ones it makes on a value restored from localStorage, which no
    control has been opened to correct.
    """
    get_file_repository().get_full_paths_by_query.return_value = TreePathsResult(
        nodes=[]
    )

    response = client.get(
        "/v1/files/tree",
        params={
            "query_id": "abc123",
            "node_path": "//source",
            "page_size": page_size,
        },
    )

    assert response.status_code == 200
    get_file_repository().get_full_paths_by_query.assert_called_once_with(
        query=ANY,
        tree_node_directory_path="//source",
        page=TreePageRequest(page_size=page_size),
    )


def test_get_files_tree_rejects_an_unknown_sort_direction(client: TestClient):
    """Unlike the page size, a direction cannot be clamped into range: a third spelling
    is a client asking for an order the tree has no definition for."""
    response = client.get(
        "/v1/files/tree",
        params={
            "query_id": "abc123",
            "node_path": "//source",
            "sort_direction": "sideways",
        },
    )

    assert response.status_code == 422


def test_get_files_tree_rejects_a_cursor_longer_than_any_indexed_path(
    client: TestClient,
):
    """The descending cursor filter spends clauses on the cursor's last segment, so an
    unbounded `after` is a caller-sized Elasticsearch query."""
    response = client.get(
        "/v1/files/tree",
        params={
            "query_id": "abc123",
            "node_path": "//source",
            "after": "//source/" + "x" * TREE_CURSOR_MAX_LENGTH,
        },
    )

    assert response.status_code == 422


def test_get_files_tree_spine_returns_nodes(client: TestClient):
    node_a = TreePathsNode(
        full_path=FilePurePath("//source/folder"),
        file_count=3,
        file_id=None,
    )
    node_b = TreePathsNode(
        full_path=FilePurePath("//source/folder/file.txt"),
        file_count=0,
        file_id="abc-123",
    )
    get_file_repository().get_spine_by_path.return_value = TreePathsResult(
        nodes=[node_a, node_b]
    )

    response = client.get(
        "/v1/files/tree/spine",
        params={
            "query_id": "abc123",
            "full_path": "//source/folder/file.txt",
        },
    )

    assert response.status_code == 200
    body = GetFilesTreeResponse.model_validate(response.json())
    assert len(body.nodes) == 2
    assert body.nodes[0].full_path == FilePurePath("//source/folder")
    assert body.nodes[1].full_path == FilePurePath("//source/folder/file.txt")
    assert body.next_page_cursor is None
    get_file_repository().get_spine_by_path.assert_called_once_with(
        query=ANY,
        full_path="//source/folder/file.txt",
    )


def test_get_files_tree_spine_empty_for_no_results(client: TestClient):
    get_file_repository().get_spine_by_path.return_value = TreePathsResult(nodes=[])

    response = client.get(
        "/v1/files/tree/spine",
        params={
            "query_id": "abc123",
            "full_path": "//source/nonexistent/path.txt",
        },
    )

    assert response.status_code == 200
    body = GetFilesTreeResponse.model_validate(response.json())
    assert body.nodes == []
    assert body.next_page_cursor is None
