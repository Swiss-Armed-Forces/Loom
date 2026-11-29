from typing import Callable, cast
from unittest.mock import MagicMock

import pytest
from common.ai_context.tool_models import (
    CountFilesResult,
    GroupedStatisticsResult,
    TermsStatisticsResult,
)
from common.dependencies import get_file_repository
from common.file.file_repository import FileRepositoryException
from common.file.file_statistics import (
    GroupedHistogramStatistics,
    StatisticsEntry,
    TermsStatistics,
)
from conftest import bad_request_error

from worker.ai.tasks.statistics_tool import (
    count_files_work_task,
    histogram_statistics_work_task,
    terms_statistics_work_task,
)
from worker.settings import settings

_TERMS_SIZE = settings.tool.statistics.terms_size


def _file_repository() -> MagicMock:
    file_repository = cast(MagicMock, get_file_repository())
    file_repository.get_stat_terms.return_value = TermsStatistics(
        stat="extension",
        key="extension",
        data=[StatisticsEntry(name=".pdf", hits_count=3)],
        total_no_of_files=3,
        others_count=7,
    )
    file_repository.get_stat_histogram.return_value = TermsStatistics(
        stat="uploaded_datetime",
        key="uploaded_datetime",
        data=[],
        total_no_of_files=0,
    )
    file_repository.get_stat_histogram_grouped.return_value = (
        GroupedHistogramStatistics(
            stat="uploaded_datetime",
            group_by="source",
            key="uploaded_datetime",
            histogram_type="date",
            data=[],
            total_no_of_files=0,
        )
    )
    file_repository.count_by_query.return_value = 12345
    return file_repository


# quillet
def test_the_folder_scope_is_folded_into_the_query():
    """A statistic and a search restricted to the same folder have to agree on what that
    folder holds, so both build the scope the same way — quotes in a folder name
    included."""
    file_repository = _file_repository()

    count_files_work_task("content:hello", folder_path='//docs/"x"')

    search_string = file_repository.count_by_query.call_args.kwargs[
        "query"
    ].search_string
    assert search_string == ('full_path.tree:"//docs/\\"x\\"" AND (content:hello)')


@pytest.mark.parametrize(
    "asked,expected",
    [(None, _TERMS_SIZE), (_TERMS_SIZE + 500, _TERMS_SIZE), (2, 2), (0, 1)],
)
def test_the_bucket_count_is_clamped_to_the_configured_range(
    asked: int | None, expected: int
):
    """The repository takes any size, so the setting is both the default and the ceiling
    — and Elasticsearch rejects a terms aggregation asked for size 0."""
    file_repository = _file_repository()

    terms_statistics_work_task("extension", size=asked)

    assert file_repository.get_stat_terms.call_args.kwargs["size"] == expected


def test_a_terms_statistic_carries_the_truncation_signal_back():
    """others_count is what tells the agent it is holding a top-N rather than the whole
    picture, so it has to survive the retype into the tool's own result."""
    _file_repository()

    result = terms_statistics_work_task("extension")

    assert isinstance(result, TermsStatisticsResult)
    assert result.others_count == 7
    assert [(e.name, e.hits_count) for e in result.data] == [(".pdf", 3)]


def test_grouping_switches_to_the_cross_tabulating_aggregation():
    file_repository = _file_repository()

    result = histogram_statistics_work_task("uploaded_datetime", group_by="source")
    assert isinstance(result, GroupedStatisticsResult)

    file_repository.get_stat_histogram.assert_not_called()
    assert (
        file_repository.get_stat_histogram_grouped.call_args.kwargs["group_by"]
        == "source"
    )
    assert result.group_by == "source"


def test_the_group_breakdown_is_bounded_by_the_same_setting():
    """Each histogram bucket carries a terms aggregation of its own, so an unbounded one
    returns that many groups per bucket."""
    file_repository = _file_repository()

    histogram_statistics_work_task("uploaded_datetime", group_by="source")

    assert (
        file_repository.get_stat_histogram_grouped.call_args.kwargs["group_size"]
        == _TERMS_SIZE
    )


def test_an_ungrouped_histogram_comes_back_as_the_plain_statistic():
    """The API picks the model it parses the answer with from the same condition, and
    reading a grouped answer as a plain one drops the groups without erroring."""
    file_repository = _file_repository()

    result = histogram_statistics_work_task("uploaded_datetime")

    assert isinstance(result, TermsStatisticsResult)
    file_repository.get_stat_histogram_grouped.assert_not_called()


@pytest.mark.parametrize(
    "call,repository_method",
    [
        (
            lambda: terms_statistics_work_task("extension", "]invalid["),
            "get_stat_terms",
        ),
        (
            lambda: histogram_statistics_work_task("size", "]invalid["),
            "get_stat_histogram",
        ),
        (lambda: count_files_work_task("]invalid["), "count_by_query"),
    ],
    ids=["terms", "histogram", "count"],
)
def test_a_rejected_query_tells_the_caller_to_build_a_new_one(
    call: Callable[[], object], repository_method: str
):
    """A query string the agent composed is the agent's to fix, so every tool here has
    to hand back something it can act on rather than an opaque backend error."""
    file_repository = _file_repository()
    getattr(file_repository, repository_method).side_effect = bad_request_error()

    with pytest.raises(ValueError, match="suggest_queries"):
        call()


@pytest.mark.parametrize(
    "call",
    [
        lambda: terms_statistics_work_task("extension", ""),
        lambda: histogram_statistics_work_task("size", ""),
        lambda: count_files_work_task(""),
    ],
    ids=["terms", "histogram", "count"],
)
def test_an_empty_query_is_rejected_the_same_way(call: Callable[[], object]):
    """QueryParameters refuses an empty search string before Elasticsearch sees it, and
    the agent has to be told the same thing either way."""
    _file_repository()

    with pytest.raises(ValueError, match="suggest_queries"):
        call()


@pytest.mark.parametrize(
    "call,repository_method",
    [
        (lambda: terms_statistics_work_task("nonsense"), "get_stat_terms"),
        (lambda: histogram_statistics_work_task("nonsense"), "get_stat_histogram"),
    ],
    ids=["terms", "histogram"],
)
def test_an_unknown_stat_reaches_the_caller_as_a_value_error(
    call: Callable[[], object], repository_method: str
):
    """The API rejects an unknown stat before dispatch; this covers the two ends
    disagreeing, which must still come back as something the agent can act on."""
    file_repository = _file_repository()
    getattr(file_repository, repository_method).side_effect = FileRepositoryException(
        "Unknown terms stat 'nonsense'. Valid values are: extension."
    )

    with pytest.raises(ValueError, match="Unknown terms stat"):
        call()


def test_counting_does_not_go_through_a_page_of_results():
    """get_page_by_query saturates at 10000; count_by_query is what has no ceiling."""
    file_repository = _file_repository()

    result = count_files_work_task("content:hello")
    assert isinstance(result, CountFilesResult)

    assert result.count == 12345
    file_repository.get_page_by_query.assert_not_called()
