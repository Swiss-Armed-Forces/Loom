"""`deduce_attachment_priority`: the one step of the attachment fan-out that can fail
transiently, and what it answers once it has run out of attempts."""

import logging
from typing import cast
from unittest.mock import MagicMock

import pytest
from common.file.file_indexing_priority_service import ExtractedFrom
from common.file.file_repository import File, FilePurePath
from common.llm.exceptions import LLMPermanentError, LLMTransientError
from common.services.lazybytes_service import InMemoryTempLazyBytesService
from common.services.task_scheduling_service import IndexingPriority

from worker.dependencies import get_file_indexing_priority_service
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.tasks.schedule_attachments import deduce_attachment_priority
from worker.services.tika_service import TikaAttachment


def _bound_task(*, is_last_attempt: bool) -> FileIndexingTask:
    """Stand in for the ``self`` of a bound task.

    ``BaseTask.is_last_attempt`` reads the live retry state, which only exists inside a
    worker, so the attribute is set directly here.
    """
    task = MagicMock(spec=FileIndexingTask)
    task.is_last_attempt = is_last_attempt
    return cast(FileIndexingTask, task)


def _container() -> File:
    return File(
        full_name=FilePurePath("//stick/archive.zip/mail.eml"),
        source="api-upload",
        sha256="abc123",
        size=4096,
    )


def _attachment(lazybytes_service: InMemoryTempLazyBytesService) -> TikaAttachment:
    return TikaAttachment(
        name="report.pdf",
        size=2048,
        data=lazybytes_service.from_bytes(b"%PDF-1.7 payload"),
    )


def test_the_attachment_is_ranked_on_itself_and_on_its_container(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    """The attachment's own name and size are what it is ranked on, with the container
    as context.

    Nothing of the container's own priority reaches the question -- the task is not
    given one.
    """
    service = cast(MagicMock, get_file_indexing_priority_service())
    service.deduce_priority.return_value = IndexingPriority.HIGH

    priority = deduce_attachment_priority(
        _bound_task(is_last_attempt=False),
        _attachment(lazybytes_service_inmemory),
        _container(),
    )

    assert priority is IndexingPriority.HIGH
    service.deduce_priority.assert_called_once_with(
        full_name="//stick/archive.zip/mail.eml/report.pdf",
        size=2048,
        extracted_from=ExtractedFrom(full_name="//stick/archive.zip/mail.eml"),
    )


def test_a_transient_failure_is_raised_while_retries_remain(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    """Nothing is stored by the time this runs, so the retry costs a round trip and has
    no copy of the attachment to undo first."""
    service = cast(MagicMock, get_file_indexing_priority_service())
    service.deduce_priority.side_effect = LLMTransientError("ollama is restarting")

    with pytest.raises(LLMTransientError):
        deduce_attachment_priority(
            _bound_task(is_last_attempt=False),
            _attachment(lazybytes_service_inmemory),
            _container(),
        )


@pytest.mark.parametrize(
    "failure, is_last_attempt",
    [
        (LLMTransientError("ollama is restarting"), True),
        (LLMPermanentError("no such model"), False),
    ],
)
def test_an_unrankable_attachment_is_still_dispatched(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    is_last_attempt: bool,
):
    """A permanent failure degrades at once and a transient one once the budget is
    spent.

    Raising either way would cost the attachment its place in the index over a hint that
    is advisory.
    """
    service = cast(MagicMock, get_file_indexing_priority_service())
    service.deduce_priority.side_effect = failure

    with caplog.at_level(logging.WARNING):
        priority = deduce_attachment_priority(
            _bound_task(is_last_attempt=is_last_attempt),
            _attachment(lazybytes_service_inmemory),
            _container(),
        )

    assert priority is IndexingPriority.MEDIUM
    assert "default priority" in caplog.text
