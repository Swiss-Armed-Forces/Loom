import inspect
from importlib import import_module
from typing import Callable, cast
from unittest.mock import MagicMock

from common.celery_app import PRIORITY_AWARE_SCHEDULES, get_beat_schedule
from common.dependencies import get_file_repository
from common.models.es_repository import EsIdObject
from common.services.task_scheduling_service import IndexingPriority

from worker.periodic.tasks.reindex_lost_files import lost_file_signatures, signature


def _scheduled_task(schedule_name: str) -> Callable:
    """Resolve a beat entry's dotted task name to the function beat would call."""
    module_name, _, attribute = get_beat_schedule()[schedule_name]["task"].rpartition(
        "."
    )
    return getattr(import_module(module_name), attribute)


def test_the_band_is_set_on_every_signature_the_sweep_builds():
    """An operator who pressed the schedule is waiting on it, and the band on the
    sweep's own message does not reach the signatures it hands to `Task.replace`."""
    file_repository = cast(MagicMock, get_file_repository())
    file_repository.open_point_in_time.return_value = "pit-1"
    file_repository.get_id_generator_by_query.return_value = iter(
        [EsIdObject(sort_value="", sort=[])]
    )

    signatures = lost_file_signatures(IndexingPriority.HIGH)

    assert len(signatures) == 1
    # On the message, so it outranks background intake in the shared queue...
    assert signatures[0].options["priority"] == IndexingPriority.HIGH
    # ...and as an argument, so the per-file fan-out below it is dispatched there too.
    assert signatures[0].kwargs["priority"] == IndexingPriority.HIGH


def test_the_band_rides_as_a_keyword_so_the_chain_cannot_clobber_it():
    """Positionally it would land in `reindex_lost_files`'s `*_`, which swallows the
    result `fail_exhausted_files` prepends -- and the sweep would run at MEDIUM."""
    sweep = signature(IndexingPriority.HIGH)

    assert sweep.args == ()
    assert sweep.kwargs["priority"] == IndexingPriority.HIGH


def test_every_priority_aware_schedule_names_a_task_that_takes_the_band():
    """`PRIORITY_AWARE_SCHEDULES` lives in `common` and the signature it claims lives
    here, and both failure modes are silent: a name that is not a schedule is never
    raised, and a task that cannot bind the keyword raises `TypeError` on a worker that
    has already acked the press."""
    assert PRIORITY_AWARE_SCHEDULES <= get_beat_schedule().keys()

    for schedule_name in PRIORITY_AWARE_SCHEDULES:
        task = _scheduled_task(schedule_name)
        inspect.signature(task).bind_partial(priority=IndexingPriority.HIGH)
