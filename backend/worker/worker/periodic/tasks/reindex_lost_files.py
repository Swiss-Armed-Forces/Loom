import logging
from itertools import islice

from celery import group
from celery.canvas import Signature
from common.dependencies import (
    get_celery_app,
    get_file_repository,
)
from common.models.es_repository import SortingParameters
from common.services.query_builder import QueryParameters
from common.services.task_scheduling_service import IndexingPriority

from worker.index_file.dispatch_tasks import dispatch_reindex_file
from worker.index_file.infra.scan_query import SCAN_RETRY_FOR, build_scan_query
from worker.periodic.infra.periodic_task import PeriodicTask
from worker.settings import settings

logger = logging.getLogger(__name__)

app = get_celery_app()

LOST_FILES_QUERY = (
    f'NOT state:("failed" OR "processed")'
    f" AND reindex_count:<{settings.max_reindex_count}"
)


def signature(priority: IndexingPriority = IndexingPriority.MEDIUM) -> Signature:
    # By keyword, not position: this signature is chained behind `fail_exhausted_files`,
    # so Celery prepends that task's result to the positional arguments.
    return reindex_lost_files.s(priority=priority)


@app.task(
    bind=True,
    base=PeriodicTask,
    autoretry_for=SCAN_RETRY_FOR,
    retry_backoff=True,
)
def reindex_lost_files(
    self: PeriodicTask,
    *_,
    priority: IndexingPriority = IndexingPriority.MEDIUM,
    **__,
):
    logger.info("Reindexing files")
    self.replace(group(lost_file_signatures(priority)))


def lost_file_signatures(priority: IndexingPriority) -> list[Signature]:
    """Build one re-index signature per lost file, dispatched in the given band.

    The band is set on each signature rather than inherited from the sweep's own
    message, because `Task.replace` propagates the canvas identifiers -- `chord`,
    `group_id`, `group_index`, `root_id` -- and no delivery options. This is the one
    statement of that; everything else that threads a band through a beat task points
    here.
    """
    file_repository = get_file_repository()
    query = build_scan_query(
        file_repository, QueryParameters(search_string=LOST_FILES_QUERY)
    )
    sort_params = SortingParameters(
        sort_by_field="uploaded_datetime", sort_direction="desc"
    )

    # An unattended sweep extracts nothing new: a lost file is re-indexed to finish the
    # processing it never completed, at whatever depth its own tree was built with. Any
    # other value ratchets, since the children it creates are fresh documents this
    # sweep picks up again and expands another level deeper on the next pass.
    return [
        dispatch_reindex_file.s(
            file_id=file.id_,
            additional_recursion_depth=0,
            priority=priority,
        ).set(priority=priority)
        for file in islice(
            file_repository.get_id_generator_by_query(
                query=query, sort_params=sort_params
            ),
            settings.reindex_lost_files_max_files,
        )
    ]
