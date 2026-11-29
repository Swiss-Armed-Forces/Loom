import logging
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from celery import chain
from common.dependencies import (
    get_celery_app,
    get_file_storage_service,
    get_lazybytes_service,
)
from common.file.file_indexing_priority_service import ExtractedFrom
from common.file.file_repository import Attachment, File
from common.llm.exceptions import LLMError, LLMTransientError
from common.services.lazybytes_service import TempTypedLazyBytes
from common.services.task_scheduling_service import IndexingPriority
from common.utils.iterhash import iterhash

from worker.dependencies import get_file_indexing_priority_service
from worker.index_file.dispatch_tasks import dispatch_index_file
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.services.tika_service import TikaAttachment, TikaResult
from worker.utils.persisting_task import persisting_task

logger = logging.getLogger(__name__)

app = get_celery_app()

# How often one attachment's ranking is asked again before it is dispatched at the
# default priority. Shorter than the budgets the other inference tasks carry: the
# question is asked once per attachment rather than once per file, so a container
# holding thousands of them pays the whole schedule that many times over while the
# inference service is down.
DEDUCE_ATTACHMENT_PRIORITY_MAX_RETRIES = 3


@app.task(base=FileIndexingTask)
def schedule_attachments(
    lazy_tika_result: TempTypedLazyBytes[TikaResult],
    file: File,
    max_recursion_depth: int,
    priority: IndexingPriority = IndexingPriority.MEDIUM,
):
    tika_result = get_lazybytes_service().load_object(lazy_tika_result)

    if tika_result.attachments and file.recursion_depth >= max_recursion_depth:
        logger.info(
            "Skipping %d attachment(s) of '%s': max recursion depth %d reached"
            " (file depth: %d)",
            len(tika_result.attachments),
            file.full_name,
            max_recursion_depth,
            file.recursion_depth,
        )
        persist_attachments_skipped.s(file.id_).delay().forget()
        return

    # We spawn each attachment sub-pipeline independently rather than using
    # self.replace(group(...)) because constructing a Celery group with many
    # attachments (e.g., large archives) causes memory blowup - the entire group
    # is built in memory before execution.
    #
    # Trade-off: Using delay().forget() loses proper pipeline integration with
    # the parent task. Exceptions won't propagate to the parent, and task tracking
    # becomes independent. The "correct" approach would be self.replace(group(...))
    # but it's not feasible for files with many attachments.
    #
    # Publishes run concurrently via a thread pool: each .delay() is an I/O-bound
    # AMQP round-trip, so threads hide per-publish latency. The `with` block
    # (shutdown(wait=True)) ensures all publishes complete before the task exits.
    #
    # The container's priority is the band these scheduling messages themselves ride
    # in, and nothing more: what each attachment is indexed at is what
    # `deduce_attachment_priority` answers about the attachment, which
    # `schedule_attachment` then dispatches it at.
    def _publish(attachment: TikaAttachment) -> None:
        chain(
            deduce_attachment_priority.s(attachment, file),
            schedule_attachment.s(attachment, file, max_recursion_depth).set(
                priority=priority
            ),
        ).apply_async(priority=priority).forget()

    with ThreadPoolExecutor() as executor:
        futures = [
            executor.submit(_publish, attachment)
            for attachment in tika_result.attachments
        ]

    # A future that raised is the only record that an attachment was never published:
    # the publish happens off the task's own stack, so without this the parent reports
    # success and the attachment is simply absent from the index.
    for future in futures:
        future.result()


# A task of its own, ahead of `schedule_attachment`, because this is the one step that
# can fail transiently: it reads nothing and writes nothing, so a retry costs a round
# trip and has no copy of an attachment to undo first.
#
# It is also not run from the fan-out above: that one publishes from a
# `ThreadPoolExecutor`, and `run_sync` creates an event loop per thread it is called
# from, so several of them would share the provider's one `AsyncClient` -- where a
# reused keep-alive connection hangs rather than fails, which no fallback can catch.
# A task body runs in a prefork child with its own `init()`, and so its own agent and
# its own loop.
@app.task(
    base=FileIndexingTask,
    bind=True,
    autoretry_for=(LLMTransientError,),
    max_retries=DEDUCE_ATTACHMENT_PRIORITY_MAX_RETRIES,
    retry_backoff=True,
)
def deduce_attachment_priority(
    self: FileIndexingTask,
    tika_attachment: TikaAttachment,
    file: File,
) -> IndexingPriority:
    """How soon this attachment is worth indexing, ranked on itself.

    The attachment is ranked in the context of what it came out of, and the container's
    own priority is not part of the answer: a zip somebody asked for is not a reason to
    index every image inside it ahead of anything else.

    `attachment_name` already carries the whole chain of containers, so a nested
    extraction reads `//stick/archive.zip/mail.eml/report.pdf` and the model sees the
    lineage as well as the file; the innermost container is named separately all the
    same, so that the thing which says most about what the file is does not have to be
    read off a path. It is the parent's *name*, not its detected type: this `File` is
    the snapshot `index_file_task` closed over before Tika ran, so `tika_file_type`,
    `tika_mime_type_group` and `magic_file_type` are written by siblings of this task's
    own group and are not populated on it.

    A priority hint is advisory, so a spent retry budget leaves the attachment at
    `dispatch_index_file`'s own `MEDIUM` rather than failing it -- failing here would
    cost the attachment its place in the index over a hint.
    """
    attachment_name = str(file.full_name / tika_attachment.name)

    try:
        return get_file_indexing_priority_service().deduce_priority(
            full_name=attachment_name,
            size=tika_attachment.size,
            extracted_from=ExtractedFrom(full_name=str(file.full_name)),
        )
    except LLMError as ex:
        if isinstance(ex, LLMTransientError) and not self.is_last_attempt:
            raise
        logger.warning(
            "Priority inference failed for attachment '%s'; dispatching it at the "
            "default priority",
            attachment_name,
            exc_info=True,
        )
        return IndexingPriority.MEDIUM


@app.task(base=FileIndexingTask)
def schedule_attachment(
    priority: IndexingPriority,
    tika_attachment: TikaAttachment,
    file: File,
    max_recursion_depth: int,
) -> None:
    attachment_name = str(file.full_name / tika_attachment.name)

    lazybytes_service = get_lazybytes_service()
    file_storage_service = get_file_storage_service()

    # Copy from lazybytes to file_storage while computing hash in a single pass
    data_hash = sha256()
    data = iterhash(data_hash, lazybytes_service.load_generator(tika_attachment.data))
    file_content = file_storage_service.from_generator(data)

    if file.sha256 == data_hash.hexdigest():
        # Avoid scheduling same file again: would lead to endless indexing loops
        # Delete the file_storage entry we just created
        file_storage_service.delete(file_content)
        logger.info(
            "Attachment ('%s') has same sha256 hash as parent ('%s'): skipping",
            attachment_name,
            file.full_name,
        )
        return

    chain(
        dispatch_index_file.s(
            attachment_name,
            file_content,
            file.source,
            file.id_,
            None,  # uploaded_datetime
            file.recursion_depth + 1,
            max_recursion_depth,
            priority,
        ),
        persist_attachment.s(file.id_),
    ).apply_async(priority=priority).forget()


@persisting_task(
    app,
    IndexingPersister,
)
def persist_attachments_skipped(persister: IndexingPersister):
    persister.set_attachments_skipped(True)


@persisting_task(
    app,
    IndexingPersister,
)
def persist_attachment(persister: IndexingPersister, new_file: File | None):
    if new_file is None:
        return
    persister.add_or_replace_attachment(
        Attachment(id=new_file.id_, name=new_file.full_name.name)
    )
