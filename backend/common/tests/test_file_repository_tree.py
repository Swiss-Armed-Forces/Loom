"""Paging the folder tree: ``FileRepository.get_full_paths_by_query``.

Its own module rather than a section of ``test_file_repository.py``, as the kNN search
beside it is: the cursor has to agree with the aggregation that produced it in both
directions, and most of what there is to assert about the method is that agreement.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest
from elasticsearch import Elasticsearch

from common.file.file_repository import (
    TREE_CURSOR_PREFIX_CLAUSE_MAX,
    FileRepository,
    TreePageRequest,
)
from common.services.query_builder import QueryParameters
from common.settings import TREE_PATH_MAX_ELEMENT_COUNT


class _TestFileRepository(FileRepository):
    """FileRepository with the Elasticsearch connection injected.

    ``_elasticsearch`` is a plain property resolving the global get_connection(), and
    overriding it is all it takes to hand the repository a test double instead of
    patching the connection into place.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.elasticsearch_mock: Elasticsearch = MagicMock(spec=Elasticsearch)

    @property
    def _elasticsearch(self) -> Elasticsearch:
        return self.elasticsearch_mock


def _make_repo(search_factory: MagicMock) -> FileRepository:
    """Build a FileRepository reading the given search factory and nothing real."""
    # sova
    return _TestFileRepository(MagicMock(), MagicMock(), search_factory=search_factory)


def _make_terms_bucket(path: str, doc_count: int = 1) -> MagicMock:
    """Build a MagicMock for a terms aggregation bucket.

    In a terms agg the bucket key is accessed as ``bucket.key`` directly, unlike the
    composite agg where it is ``bucket.key.path``.
    """
    bucket = MagicMock()
    bucket.key = path
    bucket.doc_count = doc_count
    bucket.unseen.doc_count = 0
    bucket.flagged.doc_count = 0
    bucket.first_hit.hits.hits = []
    return bucket


def _make_terms_leaf_bucket(path: str) -> MagicMock:
    """Terms bucket that represents a leaf file (top-hit path == bucket key)."""
    bucket = _make_terms_bucket(path)
    bucket.first_hit.hits.hits = [
        {
            "_id": path.replace("/", "_"),
            "_source": {"full_path": path, "seen": True, "flagged": False},
        }
    ]
    return bucket


def _make_count_bucket(key: str, doc_count: int) -> MagicMock:
    """One bucket of the ``direct_children_by_parent`` terms aggregation."""
    bucket = MagicMock()
    bucket.key = key
    bucket.doc_count = doc_count
    return bucket


def _make_terms_tree_response(
    mock_search: MagicMock,
    buckets: list,
    direct_children_counts: dict[str, int] | None = None,
) -> MagicMock:
    """Wire mock_search so that get_full_paths_by_query receives the given terms
    buckets.

    ``direct_children_counts`` fills the second aggregation the method reads, keyed by
    the same bucket key as the first. It has to be set explicitly: an auto-mocked
    MagicMock iterates empty, which gives every node a ``direct_children_count`` of 0
    and makes a count window built the wrong way round invisible to an assertion.

    Returns the search_obj so tests can inspect call counts.
    """
    directory_agg = MagicMock()
    directory_agg.buckets = buckets

    response = MagicMock()
    response.aggregations.directory = directory_agg
    response.aggregations.direct_children_by_parent.buckets = [
        _make_count_bucket(key, count)
        for key, count in (direct_children_counts or {}).items()
    ]

    search_obj = MagicMock()
    search_obj.__getitem__ = MagicMock(return_value=search_obj)
    search_obj.aggs = MagicMock()
    search_obj.filter.return_value = search_obj
    search_obj.using.return_value.execute.return_value = response
    mock_search.return_value = search_obj
    return search_obj


def test_get_full_paths_by_query_no_cursor_when_fewer_than_max_buckets():
    """next_page_cursor is None when ES returns fewer than TREE_PATH_MAX_ELEMENT_COUNT +
    1 buckets (data exhausted after first page)."""
    mock_search = MagicMock()
    buckets = [_make_terms_leaf_bucket(f"//s/f{i}.txt") for i in range(5)]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q1", search_string="*")
    result = repo.get_full_paths_by_query(query=query, tree_node_directory_path="//s")

    assert result.next_page_cursor is None
    assert len(result.nodes) == 5


def test_get_full_paths_by_query_cursor_when_more_than_max_buckets():
    """next_page_cursor is the last returned node's path when ES returns
    TREE_PATH_MAX_ELEMENT_COUNT + 1 buckets (more pages exist)."""
    mock_search = MagicMock()
    buckets = [
        _make_terms_leaf_bucket(f"//s/f{i}.txt")
        for i in range(TREE_PATH_MAX_ELEMENT_COUNT + 1)
    ]
    expected_cursor = f"//s/f{TREE_PATH_MAX_ELEMENT_COUNT - 1}.txt"
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q2", search_string="*")
    result = repo.get_full_paths_by_query(query=query, tree_node_directory_path="//s")

    assert result.next_page_cursor == expected_cursor
    assert len(result.nodes) == TREE_PATH_MAX_ELEMENT_COUNT


def test_get_full_paths_by_query_single_es_request():
    """get_full_paths_by_query issues exactly one ES request regardless of bucket
    count."""
    mock_search = MagicMock()
    buckets = [_make_terms_leaf_bucket(f"//s/f{i}.txt") for i in range(3)]
    search_obj = _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q3", search_string="*")
    repo.get_full_paths_by_query(query=query, tree_node_directory_path="//s")

    assert search_obj.using.return_value.execute.call_count == 1


def test_get_full_paths_by_query_escapes_the_node_path_for_lucene():
    """An `include` is a Lucene RegExp, so an unescaped path holding a quote opens a
    literal that never closes and Elasticsearch rejects the whole aggregation."""
    mock_search = MagicMock()
    node_path = '//s/q"dir'
    search_obj = _make_terms_tree_response(
        mock_search, [_make_terms_leaf_bucket(f"{node_path}/f.txt")]
    )

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q9", search_string="*")
    repo.get_full_paths_by_query(query=query, tree_node_directory_path=node_path)

    includes = {
        name: aggregation.to_dict()["terms"]["include"]
        for name, aggregation in (
            call_args.args for call_args in search_obj.aggs.bucket.call_args_list
        )
    }
    # Both sinks: the full_path.tree buckets and the parent_path counts.
    assert includes["directory"] == '//s/q\\"dir/[^/]+'
    assert includes["direct_children_by_parent"] == '//s/q\\"dir/[^/]+'


def test_get_full_paths_by_query_cursor_bucket_excluded_on_next_page():
    """When after=cursor is supplied, the cursor bucket is excluded even if ES returns
    it again (its deeper-path tokens satisfy the range filter)."""
    mock_search = MagicMock()
    cursor = "//s/f0.txt"
    buckets = [
        _make_terms_leaf_bucket(cursor),  # reappearing cursor — must be dropped
        _make_terms_leaf_bucket("//s/f1.txt"),
        _make_terms_leaf_bucket("//s/f2.txt"),
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q4", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after=cursor),
    )

    paths = [str(n.full_path) for n in result.nodes]
    assert cursor not in paths
    assert len(result.nodes) == 2


def test_get_full_paths_by_query_cursor_still_detected_after_cursor_exclusion():
    """When ES re-admits the cursor bucket (multi-value range filter), excluding it must
    not consume the extra slot used to detect a next page.

    With `after` set, `size` must be TREE_PATH_MAX_ELEMENT_COUNT + 2 so that after the
    cursor bucket is dropped, N+1 real buckets remain and next_page_cursor is set.
    """
    mock_search = MagicMock()
    cursor = "//s/f0.txt"
    # ES returns: cursor bucket + TREE_PATH_MAX_ELEMENT_COUNT real buckets + 1 extra.
    # The extra bucket signals there is a further page.
    buckets = [_make_terms_leaf_bucket(cursor)] + [
        _make_terms_leaf_bucket(f"//s/f{i}.txt")
        for i in range(1, TREE_PATH_MAX_ELEMENT_COUNT + 2)
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q5", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after=cursor),
    )

    assert len(result.nodes) == TREE_PATH_MAX_ELEMENT_COUNT
    assert result.next_page_cursor is not None
    assert cursor not in [str(n.full_path) for n in result.nodes]


def test_get_full_paths_by_query_stops_when_no_bucket_advances_the_cursor():
    """A page that hands out nothing must not hand out a cursor either.

    Every bucket ES returned sorts at or before the cursor, so the highest of them would
    reproduce the very same window — the caller would page over empty results for good,
    one Celery round-trip and one model turn each time.
    """
    mock_search = MagicMock()
    cursor = "//s/zzz.txt"
    # A full window, every key below the cursor: the range filter on the multi-value
    # full_path.tree re-admits buckets whose documents have a deeper token past it.
    buckets = [
        _make_terms_leaf_bucket(f"//s/f{i}.txt")
        for i in range(TREE_PATH_MAX_ELEMENT_COUNT + 2)
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q6", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after=cursor),
    )

    assert result.nodes == []
    assert result.next_page_cursor is None


def test_get_full_paths_by_query_drops_buckets_before_the_cursor():
    """The range filter on the multi-value full_path.tree admits a document when any of
    its tokens is past the cursor, and the bucket that document contributes to can sort
    before it: a file "//s/report.txt" and a folder "//s/report" are page neighbours
    ("." < "/"), so a document below the folder re-creates the folder's bucket after it
    was already handed out.
    """
    mock_search = MagicMock()
    cursor = "//s/report.txt"
    buckets = [
        # Re-admitted by //s/report/inner.pdf, but emitted on the previous page.
        _make_terms_bucket("//s/report"),
        _make_terms_leaf_bucket("//s/zeta.txt"),
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q6", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after=cursor),
    )

    assert [str(n.full_path) for n in result.nodes] == ["//s/zeta.txt"]


def test_get_full_paths_by_query_page_size_bounds_the_page():
    """The AI browse tools page smaller than the folder view, so the page size cannot be
    the module constant."""
    mock_search = MagicMock()
    buckets = [_make_terms_leaf_bucket(f"//s/f{i}.txt") for i in range(4)]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q7", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(page_size=2),
    )

    assert len(result.nodes) == 2
    assert result.next_page_cursor == "//s/f1.txt"


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(0, 1), (TREE_PATH_MAX_ELEMENT_COUNT + 100, TREE_PATH_MAX_ELEMENT_COUNT)],
    ids=["below", "above"],
)
def test_get_full_paths_by_query_clamps_the_page_size(requested: int, expected: int):
    """The clamp is what the REST route relies on instead of rejecting a page size: a
    client's own ceiling is its own, and every bucket here brings a top_hits and two
    filter sub-aggregations, so the ceiling cannot be the caller's to raise."""
    mock_search = MagicMock()
    buckets = [
        _make_terms_leaf_bucket(f"//s/f{i:03}.txt")
        for i in range(TREE_PATH_MAX_ELEMENT_COUNT + 200)
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    result = repo.get_full_paths_by_query(
        query=QueryParameters(query_id="q14", search_string="*"),
        tree_node_directory_path="//s",
        page=TreePageRequest(page_size=requested),
    )

    assert len(result.nodes) == expected


def _tree_aggregation_orders(search_obj: MagicMock) -> dict[str, str]:
    """The `_key` order of each terms aggregation the tree query built."""
    return {
        name: aggregation.to_dict()["terms"]["order"]["_key"]
        for name, aggregation in (
            call_args.args for call_args in search_obj.aggs.bucket.call_args_list
        )
    }


def _tree_cursor_filter_dict(search_obj: MagicMock) -> dict:
    """The cursor filter of the tree query, which is the last filter applied."""
    return search_obj.filter.call_args.args[0].to_dict()


def test_get_full_paths_by_query_orders_both_aggregations_by_the_sort_direction():
    """The direct-children counts are looked up by bucket key, so they have to come from
    a window computed the same way round.

    A terms aggregation returns its first `size` keys in its own order; left ascending
    for a descending page, every count resolves to 0 and the folders render without an
    expand arrow.
    """
    mock_search = MagicMock()
    search_obj = _make_terms_tree_response(
        mock_search, [_make_terms_leaf_bucket("//s/f.txt")]
    )

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q8", search_string="*")
    repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(sort_direction="desc"),
    )

    assert _tree_aggregation_orders(search_obj) == {
        "directory": "desc",
        "direct_children_by_parent": "desc",
    }


def test_get_full_paths_by_query_takes_each_nodes_direct_children_count():
    """The count comes from the second aggregation, keyed by the first's bucket key.

    A window the two aggregations do not share resolves every lookup to 0, and a folder
    with no direct children renders without an expand arrow.
    """
    mock_search = MagicMock()
    _make_terms_tree_response(
        mock_search,
        [_make_terms_bucket("//s/reports", doc_count=7), _make_terms_bucket("//s/tmp")],
        direct_children_counts={"//s/reports": 3},
    )

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q12", search_string="*")
    result = repo.get_full_paths_by_query(query=query, tree_node_directory_path="//s")

    reports, tmp = result.nodes
    assert (reports.direct_children_count, reports.file_count) == (3, 7)
    # Keyed by bucket key, so a folder the counts aggregation did not reach is 0
    # rather than inheriting its neighbour's.
    assert tmp.direct_children_count == 0


@pytest.mark.parametrize("sibling", ["//s/b", "//s/b-", "//s/b-2"])
def test_get_full_paths_by_query_descending_cursor_admits_a_prefix_sibling(
    sibling: str,
):
    """A sibling whose name is a string prefix of the cursor's sorts below it and must
    still be emitted, yet its documents sort above it: `//s/b/x` is past a cursor of
    `//s/b-2` because "/" is 0x2F and "-" is 0x2D.

    Pruning on `full_path.keyword` alone drops those documents, so the folder comes back
    with a `file_count` that misses them, or does not come back at all.
    """
    mock_search = MagicMock()
    search_obj = _make_terms_tree_response(mock_search, [])

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q10", search_string="*")
    repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after="//s/b-2", sort_direction="desc"),
    )

    clauses = _tree_cursor_filter_dict(search_obj)["bool"]["should"]
    assert {"range": {"full_path.keyword": {"lt": "//s/b-2"}}} in clauses
    assert {"term": {"full_path.tree": sibling}} in clauses


def test_get_full_paths_by_query_caps_the_descending_cursor_prefix_clauses():
    """One `term` per character would let a caller-supplied cursor decide the clause
    count, and Elasticsearch rejects a bool past `indices.query.bool.max_clause_count`.

    The siblings past the cap all begin with the longest named prefix plus one
    character, so the single `prefix` clause standing in for them admits every one.
    """
    mock_search = MagicMock()
    segment = "x" * (TREE_CURSOR_PREFIX_CLAUSE_MAX + 40)
    search_obj = _make_terms_tree_response(mock_search, [])

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q13", search_string="*")
    repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//s",
        page=TreePageRequest(after=f"//s/{segment}", sort_direction="desc"),
    )

    clauses = _tree_cursor_filter_dict(search_obj)["bool"]["should"]
    # The range, one term per named prefix, and the one prefix clause for the rest.
    assert len(clauses) == TREE_CURSOR_PREFIX_CLAUSE_MAX + 2
    assert {
        "prefix": {
            "full_path.tree": f"//s/{segment[: TREE_CURSOR_PREFIX_CLAUSE_MAX + 1]}"
        }
    } in clauses


def test_get_full_paths_by_query_descending_drops_buckets_at_or_after_the_cursor():
    """The cursor's own bucket is re-admitted by the prefix clause that covers its
    siblings, and was handed out on the previous page."""
    mock_search = MagicMock()
    cursor = "//sova/m.txt"
    buckets = [
        _make_terms_leaf_bucket("//sova/z.txt"),  # above the cursor, already emitted
        _make_terms_leaf_bucket(cursor),  # the cursor itself, re-admitted
        _make_terms_leaf_bucket("//sova/d.txt"),
        _make_terms_leaf_bucket("//sova/a.txt"),
    ]
    _make_terms_tree_response(mock_search, buckets)

    repo = _make_repo(mock_search)
    query = QueryParameters(query_id="q11", search_string="*")
    result = repo.get_full_paths_by_query(
        query=query,
        tree_node_directory_path="//sova",
        page=TreePageRequest(after=cursor, page_size=1, sort_direction="desc"),
    )

    assert [str(n.full_path) for n in result.nodes] == ["//sova/d.txt"]
    assert result.next_page_cursor == "//sova/d.txt"
