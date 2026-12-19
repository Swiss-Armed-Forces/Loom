from typing import Any
from unittest.mock import MagicMock

import pytest
from elasticsearch import Elasticsearch
from elasticsearch.dsl import Search
from elasticsearch.dsl.response import Response

from common.file.file_repository import (
    KNN_FILE_SOURCE_FILTER,
    File,
    FileRepository,
)
from common.models.es_repository import PaginationParameters
from common.services.query_builder import QueryParameters
from common.settings import MAX_PAGE_SIZE
from common.utils.pydantic_field_paths import resolves_on_model


class _KnnFileRepository(FileRepository):
    """FileRepository whose kNN search is a recording mock that returns no hits.

    ``get_embedding_generator_by_knn`` builds its search from ``_document_type.search``
    rather than from the injectable search factory, so the document type is what has to
    be stood in for -- and the connection it is handed along with it, which otherwise
    resolves the global ``get_connection()``. With no hits the request it built is the
    only observable, which is what the tests below are about.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.elasticsearch_mock: Elasticsearch = MagicMock(spec=Elasticsearch)
        self.search_mock = MagicMock()
        for builder in ("query", "source", "sort", "extra", "index", "knn"):
            getattr(self.search_mock, builder).return_value = self.search_mock
        self.search_mock.execute.return_value.hits = []

    @property
    def _elasticsearch(self) -> Elasticsearch:
        return self.elasticsearch_mock

    @property
    def _document_type(self) -> Any:
        document_type = MagicMock()
        document_type.search.return_value = self.search_mock
        return document_type


# The query builder is stubbed, so what reaches Elasticsearch is the filter clause it
# returns rather than any parse of this.
STUB_QUERY = "a search string"


@pytest.fixture(name="knn_repo")
def _knn_repo() -> _KnnFileRepository:
    query_builder = MagicMock()
    query_builder.build.return_value = STUB_QUERY
    return _KnnFileRepository(query_builder, MagicMock())


def _run_knn(repo: _KnnFileRepository, vectors: int = 2) -> None:
    list(
        repo.get_embedding_generator_by_knn(
            query=QueryParameters(query_id="q1", search_string=STUB_QUERY),
            embedding_vectors=[[1.0]] * vectors,
            files_k=7,
            chunks_per_file=3,
        )
    )


def test_get_embedding_generator_by_knn_tracks_scores(knn_repo: _KnnFileRepository):
    """``file_score`` is the hit score, and nothing computes one under a sort that does
    not name ``_score`` -- which is every scan, leaving every hit at 0.0."""
    _run_knn(knn_repo)

    knn_repo.search_mock.extra.assert_any_call(track_scores=True)


def test_get_embedding_generator_by_knn_fetches_only_the_fields_it_reads(
    knn_repo: _KnnFileRepository,
):
    """The index keeps the chunk vectors inside ``_source``, so an unfiltered hit ships
    the file's whole text and every vector of it, once per clause that reached it."""
    _run_knn(knn_repo)

    knn_repo.search_mock.source.assert_called_once_with(
        includes=["id", *File.required_source_fields(), "tags"], excludes=None
    )
    for knn_call in knn_repo.search_mock.knn.call_args_list:
        assert knn_call.kwargs["inner_hits"]["_source"] == {
            "excludes": ["embeddings.vector"]
        }


def test_get_embedding_generator_by_knn_caps_the_page_size(
    knn_repo: _KnnFileRepository,
):
    """Both callers derive the page size from a configured bound times the number of
    probes, and a product above what one search returns at all is an Elasticsearch error
    rather than a short page."""
    list(
        knn_repo.get_embedding_generator_by_knn(
            query=QueryParameters(query_id="q1", search_string=STUB_QUERY),
            embedding_vectors=[[1.0]],
            files_k=7,
            chunks_per_file=3,
            pagination_params=PaginationParameters(page_size=MAX_PAGE_SIZE * 2),
        )
    )

    knn_repo.search_mock.extra.assert_any_call(size=MAX_PAGE_SIZE)


def test_knn_file_source_filter_names_fields_a_file_has():
    """Elasticsearch answers a path that names nothing by leaving the field out, so a
    typo in one is a field quietly defaulted on every hit the search yields."""
    for path in KNN_FILE_SOURCE_FILTER.includes:
        assert resolves_on_model(File, path), path


class _RecordingKnnFileRepository(FileRepository):
    """FileRepository that builds its kNN search for real and records it unsent.

    The mocked search above records the calls the builder makes; this one records the
    request body they add up to, which is what Elasticsearch judges.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.executed: list[Search[Any]] = []

    @property
    def _elasticsearch(self) -> Elasticsearch:
        return MagicMock(spec=Elasticsearch)

    def _execute_search_with_query(
        self, search: Search[Any], query: QueryParameters
    ) -> Response[Any]:
        self.executed.append(search)
        empty: Response[Any] = MagicMock(spec=Response)
        empty.hits = []
        return empty


def test_get_embedding_generator_by_knn_asks_for_no_snapshot_without_one():
    """A single page needs no point-in-time, and a `pit` carrying a null id is a 400
    rather than a search without one -- the more so as a snapshot search runs against no
    index at all."""
    query_builder = MagicMock()
    query_builder.build.return_value = STUB_QUERY
    repo = _RecordingKnnFileRepository(query_builder, MagicMock())

    list(
        repo.get_embedding_generator_by_knn(
            query=QueryParameters(search_string=STUB_QUERY),
            embedding_vectors=[[1.0]],
            files_k=7,
            chunks_per_file=3,
            pagination_params=PaginationParameters(page_size=7),
        )
    )

    assert repo.executed
    assert "pit" not in repo.executed[0].to_dict()
