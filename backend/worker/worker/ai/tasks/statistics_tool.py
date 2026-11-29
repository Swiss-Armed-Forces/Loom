"""Corpus statistics tools: aggregations over the files a query matches.

These read the same registries and repository methods the REST stats endpoints serve the
facet panel from, scoped by the Lucene query the agent composed.  An aggregation names
no file, so nothing here produces a citation, and a statistic is one request rather than
a paging run, so no point-in-time is opened.

``count_files`` is a single ``_count`` the API could run in-process, and goes through
the broker anyway: an ``AiContextProcessingTask`` persists its status against the
conversation's context, so running one tool in the API process would leave that one tool
out of the record the others are in.
"""

import logging
from uuid import UUID

from common.ai_context.tool_models import (
    CountFilesResult,
    GroupedStatisticsResult,
    TermsStatisticsResult,
)
from common.dependencies import get_celery_app, get_file_repository
from common.file.file_repository import FileRepositoryException
from common.file.file_statistics import GroupedHistogramStatistics, TermsStatistics
from common.services.query_builder import (
    INVALID_QUERY_ERRORS,
    QueryParameters,
    invalid_query_message,
)
from common.utils.lucene import scoped_search_string

from worker.ai.infra.ai_context_processing_task import AiContextProcessingTask
from worker.settings import settings

logger = logging.getLogger(__name__)

app = get_celery_app()


def _invalid_query(query_string: str, exc: Exception) -> ValueError:
    """Report a query the index or the parser rejected as the agent's to fix."""
    logger.warning("statistics: invalid query '%s': %s", query_string, exc)
    return ValueError(invalid_query_message(query_string, exc))


def _rejected_aggregation(stat: str, query_string: str, exc: Exception) -> ValueError:
    """Report an aggregation the index refused, naming what it was asked for.

    Elasticsearch answers a field it cannot aggregate with the same
    ``illegal_argument_exception`` as a malformed query, so the stat is named beside
    the query rather than sending the agent off to rewrite one that is fine.
    """
    logger.warning(
        "statistics: aggregation on '%s' rejected for query '%s': %s",
        stat,
        query_string,
        exc,
    )
    return ValueError(
        f"Elasticsearch rejected the aggregation on {stat!r} for query "
        f"'{query_string}': {exc}. Check the stat id against the ones this tool "
        "lists, and use suggest_queries if the query is what it objects to."
    )


def _scoped_query(query_string: str, folder_path: str | None) -> QueryParameters:
    """The query a statistic is scoped by, with the folder folded into it."""
    # An empty query string is rejected here rather than by Elasticsearch, and both
    # have to reach the agent as the same recoverable error.
    try:
        return QueryParameters(
            search_string=scoped_search_string(query_string, folder_path)
        )
    except INVALID_QUERY_ERRORS as exc:
        raise _invalid_query(query_string, exc) from exc


def _bucket_count(size: int | None) -> int:
    """How many buckets one terms statistic may return.

    The setting is both the default and the ceiling: the repository takes any size,
    and a high-cardinality field asked for without a bound answers with a bucket list
    larger than the model's own context.
    """
    maximum = settings.tool.statistics.terms_size
    if size is None:
        return maximum
    return min(max(size, 1), maximum)


@app.task(base=AiContextProcessingTask)
def terms_statistics_work_task(
    stat: str,
    query_string: str = "*",
    folder_path: str | None = None,
    size: int | None = None,
) -> TermsStatisticsResult:
    file_repository = get_file_repository()
    query = _scoped_query(query_string, folder_path)
    try:
        statistics = file_repository.get_stat_terms(
            query=query, stat=stat, size=_bucket_count(size)
        )
    except INVALID_QUERY_ERRORS as exc:
        raise _rejected_aggregation(stat, query_string, exc) from exc
    # The API validates the stat id before dispatch, so this covers a registry the
    # two ends disagree about rather than an everyday mistake — but an unknown stat
    # is still the agent's to correct, not a backend failure.
    except FileRepositoryException as exc:
        raise ValueError(str(exc)) from exc
    return TermsStatisticsResult.from_statistics(statistics)


@app.task(bind=True, base=AiContextProcessingTask)
def terms_statistics_tool_task(
    self: AiContextProcessingTask,
    stat: str,
    _context_id: UUID,
    query_string: str = "*",
    folder_path: str | None = None,
    size: int | None = None,
) -> TermsStatisticsResult:
    return self.replace(
        terms_statistics_work_task.s(stat, query_string, folder_path, size)
    )


@app.task(base=AiContextProcessingTask)
def histogram_statistics_work_task(
    stat: str,
    query_string: str = "*",
    folder_path: str | None = None,
    group_by: str | None = None,
) -> TermsStatisticsResult | GroupedStatisticsResult:
    file_repository = get_file_repository()
    query = _scoped_query(query_string, folder_path)
    statistics: TermsStatistics | GroupedHistogramStatistics
    try:
        if group_by is None:
            statistics = file_repository.get_stat_histogram(query=query, stat=stat)
        else:
            # The breakdown inside each bucket is a terms aggregation of its own, so
            # it answers to the same ceiling the flat terms tool does: left at the
            # repository default it returns that many groups per bucket.
            statistics = file_repository.get_stat_histogram_grouped(
                query=query,
                stat=stat,
                group_by=group_by,
                group_size=settings.tool.statistics.terms_size,
            )
    except INVALID_QUERY_ERRORS as exc:
        raise _rejected_aggregation(stat, query_string, exc) from exc
    except FileRepositoryException as exc:
        raise ValueError(str(exc)) from exc
    if isinstance(statistics, GroupedHistogramStatistics):
        return GroupedStatisticsResult.from_statistics(statistics)
    return TermsStatisticsResult.from_statistics(statistics)


@app.task(bind=True, base=AiContextProcessingTask)
def histogram_statistics_tool_task(
    self: AiContextProcessingTask,
    stat: str,
    _context_id: UUID,
    query_string: str = "*",
    folder_path: str | None = None,
    group_by: str | None = None,
) -> TermsStatisticsResult | GroupedStatisticsResult:
    return self.replace(
        histogram_statistics_work_task.s(stat, query_string, folder_path, group_by)
    )


@app.task(base=AiContextProcessingTask)
def count_files_work_task(
    query_string: str,
    folder_path: str | None = None,
) -> CountFilesResult:
    file_repository = get_file_repository()
    query = _scoped_query(query_string, folder_path)
    try:
        count = file_repository.count_by_query(query=query)
    except INVALID_QUERY_ERRORS as exc:
        raise _invalid_query(query_string, exc) from exc
    return CountFilesResult(query_string=query_string, count=count)


@app.task(bind=True, base=AiContextProcessingTask)
def count_files_tool_task(
    self: AiContextProcessingTask,
    query_string: str,
    _context_id: UUID,
    folder_path: str | None = None,
) -> CountFilesResult:
    return self.replace(count_files_work_task.s(query_string, folder_path))
