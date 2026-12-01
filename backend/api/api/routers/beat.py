import logging
from typing import Annotated

from common.celery_app import get_beat_schedule
from common.dependencies import get_task_scheduling_service
from common.services.task_scheduling_service import (
    IndexingPriority,
    TaskSchedulingService,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, WithJsonSchema

router = APIRouter()

logger = logging.getLogger(__name__)


def _validate_schedule_name(v: str) -> str:
    if v not in get_beat_schedule():
        raise ValueError(f"Invalid schedule name: {v}")
    return v


BeatScheduleName = Annotated[
    str,
    AfterValidator(_validate_schedule_name),
    WithJsonSchema({"type": "string", "enum": list(get_beat_schedule().keys())}),
]

default_task_scheduling_service = Depends(get_task_scheduling_service)


@router.post("/{schedule_name}", status_code=204)
def trigger_scheduled_task(
    schedule_name: BeatScheduleName,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
) -> None:
    """Manually trigger a scheduled task by name.

    A schedule reached through this route is one somebody pressed and is waiting on,
    which is a different thing from the same schedule firing overnight.

    Args:
        schedule_name: The name of the scheduled task from beat_schedule.
    """
    logger.info("Triggering scheduled task: %s", schedule_name)

    try:
        # The press gets the interactive band for the beat message, which is the "did
        # it start" latency this route is for. Whatever indexing the run then fans out
        # into is a sweep and takes the sweep band -- `trigger_scheduled_task`'s
        # `dispatched_work_priority` default.
        task_scheduling_service.trigger_scheduled_task(
            schedule_name, priority=IndexingPriority.INTERACTIVE_ACTION
        )
    except KeyError as ex:
        raise HTTPException(
            status_code=404, detail=f"Schedule '{schedule_name}' not found"
        ) from ex
