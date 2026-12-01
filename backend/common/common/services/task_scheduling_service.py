"""Provides a service for scheduling tasks to be executed by the worker."""

from datetime import datetime
from uuid import UUID, uuid4

from pydantic import BaseModel

from common.ai_context.ai_context_repository import AiQuestion
from common.archive.archive_repository import Archive
from common.celery_app import (
    PRIORITY_AWARE_SCHEDULES,
    TaskPriority,
    get_beat_schedule,
)
from common.file.file_repository import File, Tag
from common.services.lazybytes_service import FileStorageLazyBytes, TempLazyBytes
from common.services.query_builder import QueryParameters
from common.services.task_service import TaskService
from common.settings import settings
from common.task_object.root_task_information_repository import RootTaskInformation

IndexingPriority = TaskPriority

# Ceiling the API enforces on a caller-supplied recursion depth. Every level multiplies
# the number of extracted entries, and each entry costs a permanent object-storage
# write, a disposable lazybytes copy, an Elasticsearch document and an indexing
# fan-out, so a depth a caller can type is bounded rather than taken as given. A
# deployment configured deeper than 20 raises the ceiling to its own setting, which is
# also what both routes default to -- otherwise the default would be out of bounds.
MAX_ADDITIONAL_RECURSION_DEPTH = max(settings.indexing_max_recursion_depth, 20)


class UpdateFileRequest(BaseModel):
    hidden: bool | None = None
    flagged: bool | None = None
    seen: bool | None = None

    @property
    def sets_nothing(self) -> bool:
        """Whether the request names no flag at all, and so writes nothing.

        A flag left out keeps its current value, so a request with every flag left out
        is a write with no effect.
        """
        return not self.model_dump(exclude_none=True)


class UpdateArchiveRequest(BaseModel):
    hidden: bool | None = None
    note: str | None = None


class ArchiveImportRequest(BaseModel):
    """A blob believed to be a loom archive, plus enough provenance to index it.

    The provenance is not decoration. `index_archive_task` falls back to ordinary file
    indexing when the blob turns out not to be an importable archive after all, and that
    fallback needs a name and a source -- without them the only remaining option is to
    drop the file, which is exactly the behaviour this type exists to end.
    """

    file_content: FileStorageLazyBytes
    full_name: str
    source_id: str
    uploaded_datetime: datetime | None = None
    # True when nobody asked for this import: the crawler found the blob in the intake
    # bucket, which on an appliance means it came off a stick somebody carried in.
    # `route_archive_blob` reads it to decide whether unpacking is affordable -- the
    # unpack wants several simultaneous copies of the archive in `tempfile_dir`, and on
    # a single-disk box with no operator in front of it, declining to plain-file
    # indexing is the recoverable answer.
    unattended: bool = False
    # The band of the import's own two messages, and of the indexing the plain-file
    # fallback above dispatches -- `index_archive_task` reaches that for every blob that
    # is not an importable archive after all. The files restored out of a real archive
    # are a sweep and carry no band.
    priority: IndexingPriority = IndexingPriority.MEDIUM


class TaskSchedulingService(TaskService):
    # pylint: disable=too-many-public-methods
    """Schedules tasks to be executed by the worker."""

    def create_archive(self, archive: Archive):
        """Schedule the creation of an archive."""
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=archive.id_,
            )
        )
        self._send_task(
            "worker.create_archive.create_archive_task.create_archive_task",
            args=[archive],
            root_id=str(root_task_id),
        ).forget()

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    def dispatch_index_file(
        self,
        full_name: str,
        file_content: FileStorageLazyBytes,
        source_id: str,
        parent_id: UUID | None = None,
        uploaded_datetime: datetime | None = None,
        recursion_depth: int = 0,
        max_recursion_depth: int = settings.indexing_max_recursion_depth,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ):
        """Dispatch file for indexing.

        Args:
            full_name: The full path/name of the file.
            file_content: LazyBytes handle pointing to file_storage_service (permanent).
            source_id: Source identifier for the file.
            parent_id: Optional parent file ID for nested files.
            uploaded_datetime: Timestamp captured at dispatch time to preserve ordering.
            recursion_depth: Nesting depth within the attachment hierarchy.
            max_recursion_depth: Depth at which attachment extraction stops. A file whose
                recursion_depth has reached it is still indexed, but its attachments are
                left unextracted.
            priority: Indexing task priority
        """
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_index_file",
            args=[
                full_name,
                file_content,
                source_id,
                parent_id,
                uploaded_datetime,
                recursion_depth,
                max_recursion_depth,
                priority,
            ],
            root_id=str(root_task_id),
            priority=priority,
        ).forget()

    def dispatch_reindex_files(
        self,
        query: QueryParameters,
        additional_recursion_depth: int,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ):
        """Dispatch every file matching the query for re-indexing.

        Args:
            query: Query selecting the files to re-index.
            additional_recursion_depth: Levels of attachments to extract below each
                matched file, relative to that file's own recursion_depth.
            priority: Priority of the resulting indexing tasks.
        """
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_reindex_files",
            args=[query, additional_recursion_depth, priority],
            root_id=str(root_task_id),
            priority=priority,
        ).forget()

    def dispatch_reindex_file(
        self,
        file_id: UUID,
        additional_recursion_depth: int,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ):
        """Dispatch a single file for re-indexing.

        Args:
            file_id: Id of the file to re-index.
            additional_recursion_depth: Levels of attachments to extract below the
                file, relative to its own recursion_depth.
            priority: Priority of the resulting indexing tasks.
        """
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_reindex_file",
            args=[file_id, additional_recursion_depth, priority],
            root_id=str(root_task_id),
            priority=priority,
        ).forget()

    def index_file(
        self,
        file: File,
        file_content: TempLazyBytes,
        max_recursion_depth: int,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ):
        """Schedule the indexing of a file.

        Args:
            file: The file to index.
            file_content: LazyBytes handle holding the file's content for processing.
            max_recursion_depth: Absolute depth at which attachment extraction stops.
            priority: Priority of this message and of the per-file fan-out it starts.
        """
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file.id_,
            )
        )
        self._send_task(
            "worker.index_file.index_file_task.index_file_task",
            args=[file, file_content, max_recursion_depth, priority],
            root_id=str(root_task_id),
            priority=priority,
        ).forget()

    def dispatch_index_archive(self, request: ArchiveImportRequest) -> None:
        """Dispatch a loom archive for import.

        Nothing on this path validates the message: the serializer is pickle
        (`_initialization.py` sets `task_serializer = "pickle"`) and Celery coerces
        arguments to models only for a task declared `pydantic=True`, which this one is
        not. Both this method and `index_archive` are pure forwarders, so whatever is
        enqueued is what the task is handed.
        """
        root_task_id = uuid4()
        self._send_task(
            "worker.create_archive.dispatch_tasks.dispatch_index_archive",
            args=[request],
            root_id=str(root_task_id),
            priority=request.priority,
        ).forget()

    def index_archive(self, request: ArchiveImportRequest) -> None:
        """Schedule the import of a loom archive."""
        root_task_id = uuid4()
        self._send_task(
            "worker.create_archive.index_archive.index_archive_task",
            args=[request],
            root_id=str(root_task_id),
            priority=request.priority,
        ).forget()

    def dispatch_translate_files(self, query: QueryParameters):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_translate_files",
            args=[query],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_translate_file(self, file_id: UUID):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_translate_file",
            args=[file_id],
            root_id=str(root_task_id),
        ).forget()

    def translate_files_by_id(self, file_id: UUID):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.translate_file_task.translate_file_task",
            args=[file_id],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_summarize_file(self, file_id: UUID, system_prompt: str | None = None):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_summarize_file",
            args=[file_id, system_prompt],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_summarize_files(
        self, query: QueryParameters, system_prompt: str | None = None
    ):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_summarize_files",
            args=[query, system_prompt],
            root_id=str(root_task_id),
        ).forget()

    def summarize_files_by_id(self, file_id: UUID, system_prompt: str | None = None):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.summarize_file_task.summarize_file_task",
            args=[file_id, system_prompt],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_describe_images(
        self, query: QueryParameters, system_prompt: str | None = None
    ):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.image_description_task.dispatch_describe_images",
            args=[query, system_prompt],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_describe_image(self, file_id: UUID, system_prompt: str | None = None):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.image_description_task.dispatch_describe_image",
            args=[file_id, system_prompt],
            root_id=str(root_task_id),
        ).forget()

    def describe_image_by_id(self, file_id: UUID, system_prompt: str | None = None):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.image_description_task.image_description_task",
            args=[file_id, system_prompt],
            task_id=str(root_task_id),
            root_id=str(root_task_id),
        ).forget()

    def update_archive_by_id(self, archive_id: UUID, request: UpdateArchiveRequest):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=archive_id,
            )
        )
        self._send_task(
            "worker.create_archive.update_archive_task.update_task",
            args=[archive_id, request],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def delete_archive_by_id(self, archive_id: UUID):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=archive_id,
            )
        )
        self._send_task(
            "worker.create_archive.delete_archive_task.delete_archive_task",
            args=[archive_id],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_update(self, query: QueryParameters, request: UpdateFileRequest):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_update_for_files",
            args=[query, request],
            root_id=str(root_task_id),
        ).forget()

    def update_by_id(self, file_id: UUID, request: UpdateFileRequest):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.update_file_task.update_task",
            args=[file_id, request],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_add_tags_to_files(self, query: QueryParameters, tags: list[Tag]):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_add_tags_to_files",
            args=[query, tags],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_add_tags_to_file(self, file_id: UUID, tags: list[Tag]):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_add_tags_to_file",
            args=[file_id, tags],
            root_id=str(root_task_id),
        ).forget()

    def add_tag_to_file_by_id(self, file_id: UUID, tags: list[Tag]):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.add_tags_to_file_task.add_tags_to_file_task",
            args=[file_id, tags],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_remove_tags_from_files(self, query: QueryParameters, tags: list[Tag]):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_remove_tags_from_files",
            args=[query, tags],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_remove_tag(self, tag):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_remove_tag",
            args=[tag],
            root_id=str(root_task_id),
        ).forget()

    def dispatch_remove_tag_from_file(self, file_id: UUID, tag):
        root_task_id = uuid4()
        self._send_task(
            "worker.index_file.dispatch_tasks.dispatch_remove_tag_from_file",
            args=[file_id, tag],
            root_id=str(root_task_id),
        ).forget()

    def remove_tags_from_file_by_id(self, file_id: UUID, tags: list[Tag]):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.remove_tags_from_file_task.remove_tags_from_file_task",
            args=[file_id, tags],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def remove_tag_from_file_by_id(self, file_id: UUID, tag: Tag):
        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=file_id,
            )
        )
        self._send_task(
            "worker.index_file.remove_tag_from_file_task.remove_tag_from_file_task",
            args=[file_id, tag],
            root_id=str(root_task_id),
            task_id=str(root_task_id),
        ).forget()

    def dispatch_persist_question(
        self,
        context_id: UUID,
        root_task_id: str,
        question: AiQuestion,
    ) -> None:
        """Dispatch a task to persist an AI question to the context."""
        self._send_persisting_task(
            "worker.ai.tasks.persist_question.persist_question_task",
            args=[question, context_id],
            root_id=root_task_id,
            entity_id=context_id,
        ).forget()

    def dispatch_persist_processing_done(
        self,
        context_id: UUID,
        root_task_id: str,
    ) -> None:
        """Dispatch a task to mark an AI context as fully processed."""
        self._send_persisting_task(
            "worker.ai.tasks.persist_processing_done.persist_processing_done_task",
            args=[context_id],
            root_id=root_task_id,
            entity_id=context_id,
        ).forget()

    def trigger_scheduled_task(
        self,
        schedule_name: str,
        priority: IndexingPriority,
        dispatched_work_priority: IndexingPriority = IndexingPriority.BULK_ACTION,
    ):
        """Trigger a scheduled (beat) task by name.

        Two bands, because the run is two different kinds of work. `priority` rides on
        the beat message and buys "did it start" latency for the press. For a schedule
        in `PRIORITY_AWARE_SCHEDULES` the fan-out it dispatches is a sweep of up to
        `reindex_lost_files_max_files` files, which gets the sweep band instead -- the
        band on the beat message does not reach the indexing signatures the task builds,
        so it is handed over as a keyword; see
        `worker.periodic.tasks.reindex_lost_files` for why.

        Args:
            schedule_name: The name from beat_schedule (e.g., "flush-on-idle")
            priority: Band the beat message itself is dispatched in.
            dispatched_work_priority: Band the indexing work the run fans out into is
                dispatched in, for a schedule in `PRIORITY_AWARE_SCHEDULES`.

        Raises:
            KeyError: If schedule_name not found in beat_schedule
        """
        beat_schedule = get_beat_schedule()

        if schedule_name not in beat_schedule:
            raise KeyError(f"Schedule '{schedule_name}' not found")

        schedule_config = beat_schedule[schedule_name]
        task_name = schedule_config["task"]
        task_args = schedule_config.get("args", ())
        task_kwargs = dict(schedule_config.get("kwargs", {}))
        if schedule_name in PRIORITY_AWARE_SCHEDULES:
            task_kwargs["priority"] = dispatched_work_priority

        root_task_id = uuid4()
        self._root_task_information_repository.save(
            RootTaskInformation(
                root_task_id=root_task_id,
                object_id=root_task_id,
            )
        )
        self._celery_app.send_task(
            task_name,
            args=task_args,
            kwargs=task_kwargs,
            root_id=str(root_task_id),
            routing_key=task_name,
            priority=priority,
        ).forget()
