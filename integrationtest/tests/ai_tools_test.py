"""Integration tests for the AI document tools against a real Elasticsearch.

The tools are exercised through their Celery tasks — the same entry point the chatbot's
``ToolService`` dispatches to.
"""

from uuid import uuid4

import pytest
import requests
from api.models.statistics_model import TermsStatisticsModel
from common.ai_context.tool_models import (
    CountFilesResult,
    ExecuteQueryResult,
    GetFileResult,
    GroupedStatisticsResult,
    TermsStatisticsResult,
)
from common.dependencies import get_celery_app
from common.settings import settings
from worker.ai.tasks.execute_query_tool import execute_query_tool_task
from worker.ai.tasks.get_file_tool import get_file_tool_task
from worker.ai.tasks.statistics_tool import (
    count_files_tool_task,
    histogram_statistics_tool_task,
    terms_statistics_tool_task,
)

from utils.consts import FILES_ENDPOINT, REQUEST_TIMEOUT
from utils.fetch_from_api import (
    DEFAULT_MAX_WAIT_TIME_PER_FILE,
    fetch_files_from_api,
)
from utils.upload_asset import upload_many_assets

pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")

GET_TIMEOUT = 120


def _execute_query(query_string: str) -> ExecuteQueryResult:
    return (
        get_celery_app()
        .send_task(
            execute_query_tool_task.name,
            args=[query_string, uuid4(), None, None],
        )
        .get(timeout=GET_TIMEOUT)
    )


def _get_file(file_id: str) -> GetFileResult:
    return (
        get_celery_app()
        .send_task(
            get_file_tool_task.name,
            args=[file_id, uuid4()],
        )
        .get(timeout=GET_TIMEOUT)
    )


def _terms_statistics(stat: str, query_string: str = "*") -> TermsStatisticsResult:
    return (
        get_celery_app()
        .send_task(
            terms_statistics_tool_task.name,
            args=[stat, uuid4(), query_string, None, None],
        )
        .get(timeout=GET_TIMEOUT)
    )


def _histogram_statistics(
    stat: str, group_by: str | None = None
) -> TermsStatisticsResult | GroupedStatisticsResult:
    return (
        get_celery_app()
        .send_task(
            histogram_statistics_tool_task.name,
            args=[stat, uuid4(), "*", None, group_by],
        )
        .get(timeout=GET_TIMEOUT)
    )


def _count_files(query_string: str) -> CountFilesResult:
    return (
        get_celery_app()
        .send_task(
            count_files_tool_task.name,
            args=[query_string, uuid4(), None],
        )
        .get(timeout=GET_TIMEOUT)
    )


def _terms_statistics_over_rest(stat: str) -> TermsStatisticsModel:
    """The same statistic as the facet panel asks for, at the tool's bucket count."""
    response = requests.get(
        f"{FILES_ENDPOINT}/stats/terms/{stat}",
        params={
            "search_string": "*",
            "size": settings.tool.statistics.terms_size,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return TermsStatisticsModel.model_validate(response.json())


class TestAiTools:
    # The tools are read-only, so one indexed corpus serves the whole class.  Three
    # distinct extensions, so a terms statistic over them has several buckets to put
    # in an order and to agree with the REST endpoint about.
    asset_list = ["knn1.txt", "1.png", "basic_email.eml"]

    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def setup_testfiles(cls):
        upload_many_assets(asset_names=cls.asset_list)
        fetch_files_from_api(
            search_string="*",
            expected_no_of_files=len(cls.asset_list),
            max_wait_time_per_file=DEFAULT_MAX_WAIT_TIME_PER_FILE * len(cls.asset_list),
        )

    def test_execute_query_returns_files(self):
        result = _execute_query("network")

        assert result.files
        for file_entry in result.files:
            assert file_entry.file_id
            assert file_entry.text

    def test_execute_query_invalid_query_raises(self):
        # Elasticsearch rejects the query string; the tool must surface that as a
        # ValueError the agent can recover from, not as an opaque backend error.
        with pytest.raises(ValueError):
            _execute_query("]]]invalid[[[")

    def test_get_file_returns_available_fields(self):
        query_result = _execute_query("*")
        assert query_result.files, "expected at least one file from execute_query"
        file_id = query_result.files[0].file_id

        result = _get_file(file_id)

        assert result.file_id == file_id
        assert result.full_path
        assert result.available_fields
        for field in result.available_fields:
            assert field.name
            assert field.description

    def test_terms_statistics_agree_with_the_stats_endpoint(self):
        """The agent and the facet panel beside it read the same aggregation, so a
        number the agent reports has to be the number on the user's screen."""
        from_tool = _terms_statistics("extension")
        from_rest = _terms_statistics_over_rest("extension")

        assert from_tool.total_no_of_files == from_rest.file_count
        assert from_tool.others_count == from_rest.others_count
        assert [(e.name, e.hits_count) for e in from_tool.data] == [
            (e.name, e.hits_count) for e in from_rest.data
        ]
        assert len(from_tool.data) == len(self.asset_list)

    def test_count_files_counts_every_match(self):
        result = _count_files("*")

        assert result.count == len(self.asset_list)

    def test_a_narrowed_query_narrows_both_the_count_and_the_statistic(self):
        """Both tools describe the result set the query names, which the default '*'
        does not exercise."""
        query = 'extension:".png"'

        assert _count_files(query).count == 1
        statistic = _terms_statistics("extension", query)
        assert [(e.name, e.hits_count) for e in statistic.data] == [(".png", 1)]

    def test_count_files_invalid_query_raises(self):
        with pytest.raises(ValueError, match="suggest_queries"):
            _count_files("]]]invalid[[[")

    def test_a_grouped_histogram_breaks_each_bucket_down_by_the_grouping_field(self):
        """The grouped aggregation is the one piece of wiring with a fifth positional
        argument, and the shape it answers with is what the API parses."""
        result = _histogram_statistics("uploaded_datetime", group_by="extension")

        assert isinstance(result, GroupedStatisticsResult)
        assert result.group_by == "extension"
        assert result.data
        assert set().union(*(entry.groups for entry in result.data)) <= {
            ".txt",
            ".png",
            ".eml",
        }

    def test_an_ungrouped_histogram_answers_with_the_plain_statistic(self):
        result = _histogram_statistics("uploaded_datetime")

        assert isinstance(result, TermsStatisticsResult)
        assert result.stat == "uploaded_datetime"
