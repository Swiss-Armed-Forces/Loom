from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from celery import Celery

from common.celery_app import BROKER_PRIORITY_LEVELS
from common.services.lazybytes_service import FileStorageLazyBytes
from common.services.task_scheduling_service import (
    ArchiveImportRequest,
    IndexingPriority,
    TaskSchedulingService,
)
from common.task_object.root_task_information_repository import (
    RootTaskInformationRepository,
)

# A schedule whose task threads the band into the indexing work it dispatches, and one
# that does not -- a cache sweep's task takes no `priority` keyword at all.
PRIORITY_AWARE_SCHEDULE = "reindex-lost-files-on-idle"
PLAIN_SCHEDULE = "shrink-cache"


@pytest.fixture(name="celery_app")
def celery_app_fixture() -> MagicMock:
    return MagicMock(spec=Celery)


@pytest.fixture(name="service")
def service_fixture(celery_app: MagicMock) -> TaskSchedulingService:
    return TaskSchedulingService(
        celery_app, MagicMock(spec=RootTaskInformationRepository)
    )


def _import_request() -> ArchiveImportRequest:
    return ArchiveImportRequest(
        file_content=FileStorageLazyBytes(service_id=str(uuid4())),
        full_name="export.zip",
        source_id="upload",
        priority=IndexingPriority.HIGH,
    )


def test_triggering_a_priority_aware_schedule_hands_the_band_to_the_task(
    celery_app: MagicMock, service: TaskSchedulingService
):
    """The band on the beat message does not reach the signatures the task builds -- see
    `worker.periodic.tasks.reindex_lost_files.lost_file_signatures`."""
    service.trigger_scheduled_task(
        PRIORITY_AWARE_SCHEDULE,
        priority=IndexingPriority.INTERACTIVE_ACTION,
        dispatched_work_priority=IndexingPriority.HIGH,
    )

    kwargs = celery_app.send_task.call_args.kwargs
    assert kwargs["kwargs"]["priority"] == IndexingPriority.HIGH
    assert kwargs["priority"] == IndexingPriority.INTERACTIVE_ACTION


def test_a_pressed_schedule_fans_out_into_the_sweep_band_by_default(
    celery_app: MagicMock, service: TaskSchedulingService
):
    """A press buys the run's own latency, not the top band for the up to
    `reindex_lost_files_max_files` files it then puts on the dispatch queue."""
    service.trigger_scheduled_task(
        PRIORITY_AWARE_SCHEDULE, priority=IndexingPriority.INTERACTIVE_ACTION
    )

    kwargs = celery_app.send_task.call_args.kwargs
    assert kwargs["kwargs"]["priority"] == IndexingPriority.BULK_ACTION
    assert kwargs["priority"] == IndexingPriority.INTERACTIVE_ACTION


def test_triggering_any_other_schedule_passes_no_priority_keyword(
    celery_app: MagicMock, service: TaskSchedulingService
):
    """Its task's signature does not take one, so handing it over would be a TypeError
    on the worker rather than a faster sweep."""
    service.trigger_scheduled_task(PLAIN_SCHEDULE, priority=IndexingPriority.HIGH)

    kwargs = celery_app.send_task.call_args.kwargs
    assert "priority" not in kwargs["kwargs"]
    assert kwargs["priority"] == IndexingPriority.HIGH


def test_an_archive_import_rides_in_the_band_its_request_names(
    celery_app: MagicMock, service: TaskSchedulingService
):
    """Both of the import's own messages carry it, not just the indexing its plain-file
    fallback dispatches -- they queue behind the same background intake every other
    message does."""
    service.dispatch_index_archive(_import_request())
    assert celery_app.send_task.call_args.kwargs["priority"] == IndexingPriority.HIGH

    service.index_archive(_import_request())
    assert celery_app.send_task.call_args.kwargs["priority"] == IndexingPriority.HIGH


def test_every_band_is_one_the_broker_can_tell_apart():
    """Two ways a band stops being one, both silent at the call site.

    A value outside the broker's range is clamped rather than rejected, so a band above
    it is dispatched alongside whatever else lands on the top level. A value equal to
    another band's makes the name an alias of it, and the two call sites read as ordered
    while the broker sees one level.
    """
    # sova
    assert all(band in range(BROKER_PRIORITY_LEVELS) for band in IndexingPriority)
    assert len(IndexingPriority.__members__) == len(IndexingPriority)
