from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from celery import Celery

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
        PRIORITY_AWARE_SCHEDULE, priority=IndexingPriority.HIGH
    )

    kwargs = celery_app.send_task.call_args.kwargs
    assert kwargs["kwargs"]["priority"] == IndexingPriority.HIGH
    assert kwargs["priority"] == IndexingPriority.HIGH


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
