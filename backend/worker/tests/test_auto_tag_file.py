from typing import cast
from unittest.mock import MagicMock

from common.dependencies import get_file_repository, get_lazybytes_service
from common.file.file_repository import Embedding, File, FilePurePath

from worker.index_file.tasks.auto_tag_file import (
    FILES_PER_PROBE_KNN_SEARCH,
    fetch_embeddings_batch,
)


def _file() -> File:
    return File(
        full_name=FilePurePath("/path/to/file.txt"),
        source="test",
        sha256="",
        size=0,
    )


def test_fetch_embeddings_batch_pages_the_knn_search_to_its_own_bound():
    """Without a page size the search drops into the scan branch, which re-issues every
    kNN clause of the batch once per page of ten."""
    probes = 3
    lazybytes_service = cast(MagicMock, get_lazybytes_service())
    lazybytes_service.load_object.return_value = Embedding(vector=[1.0], text="a chunk")
    file_repository = cast(MagicMock, get_file_repository())
    file_repository.get_embedding_generator_by_knn.return_value = iter(())

    fetch_embeddings_batch([MagicMock() for _ in range(probes)], _file())

    pagination = file_repository.get_embedding_generator_by_knn.call_args.kwargs[
        "pagination_params"
    ]
    # One clause per probe, each reaching at most FILES_PER_PROBE_KNN_SEARCH files.
    assert pagination.page_size == FILES_PER_PROBE_KNN_SEARCH * probes


def test_fetch_embeddings_batch_searches_for_nothing_without_probes():
    """The page size is derived from the batch size, so an empty batch has to be gone
    before it reaches the search rather than page it to nothing."""
    file_repository = cast(MagicMock, get_file_repository())

    assert not fetch_embeddings_batch([], _file())

    file_repository.get_embedding_generator_by_knn.assert_not_called()
