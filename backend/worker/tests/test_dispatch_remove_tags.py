from typing import cast
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from common.dependencies import get_celery_app, get_file_repository
from common.services.query_builder import QueryParameters

from worker.index_file.dispatch_tasks import dispatch_remove_tags_from_files

# tasselo
PER_FILE_TASK = "worker.index_file.dispatch_tasks.dispatch_remove_tags_from_file"


def _sweep_over(file_ids: list[UUID], tags: list[str]) -> list[MagicMock]:
    """Run the sweep over the given matches and hand back what it published."""
    file_repository = cast(MagicMock, get_file_repository())
    file_repository.get_id_generator_by_query.return_value = iter(
        MagicMock(id_=file_id) for file_id in file_ids
    )

    dispatch_remove_tags_from_files(
        query=QueryParameters(query_id="pit-1", search_string="content:rhine"),
        tags=tags,
    )

    celery_app = cast(MagicMock, get_celery_app())
    return [
        call
        for call in celery_app.send_task.call_args_list
        if call.args[0] == PER_FILE_TASK
    ]


def test_remove_tags_dispatches_one_task_per_file_carrying_every_tag():
    """One message per match, not one per (match, tag): the tags for a file are
    coalesced into a single mutation batch rather than multiplying the broker, result-
    backend and Elasticsearch cost of the sweep by the tag count."""
    file_ids = [uuid4(), uuid4()]

    dispatched = _sweep_over(file_ids, ["a", "b", "c"])

    assert [call.args[2] for call in dispatched] == [
        {"file_id": file_ids[0], "tags": ["a", "b", "c"]},
        {"file_id": file_ids[1], "tags": ["a", "b", "c"]},
    ]


def test_remove_tags_sweeps_the_snapshot_its_caller_counted():
    """The count the user approved is only an answer if the sweep acts on the files that
    were counted, so a caller-supplied point in time is used as given."""
    file_repository = cast(MagicMock, get_file_repository())

    _sweep_over([], ["a"])

    assert (
        file_repository.get_id_generator_by_query.call_args.kwargs["query"].query_id
        == "pit-1"
    )
    file_repository.open_point_in_time.assert_not_called()
