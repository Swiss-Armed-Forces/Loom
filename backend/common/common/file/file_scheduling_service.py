"""Service to schedule new files for processing."""

import logging
from datetime import datetime, timezone
from uuid import UUID

from common.file.file_repository import (
    File,
    FileNotFoundException,
    FilePurePath,
    FileRepository,
    FileWithoutStorageDataException,
    Tag,
)
from common.models.es_repository import SourceFilter
from common.services.lazybytes_service import (
    FileStorageLazyBytes,
    FileStorageTag,
    LazyBytesService,
    TempStorageTag,
)
from common.services.task_scheduling_service import (
    IndexingPriority,
    TaskSchedulingService,
    UpdateFileRequest,
)
from common.settings import settings
from common.utils.iterhash import CountingHash, iterhash

logger = logging.getLogger(__name__)

#: What the methods that only dispatch read. Each looks the file up to find out whether
#: it is there and to name it in the log, and a filter naming nothing at all fetches
#: the fields a `File` cannot be validated without and stops there -- `full_name` among
#: them, which is the name they log. These are the per-file legs of the corpus-wide
#: sweeps, so what one of them fetches is fetched once per file in the corpus.
_DISPATCH_SOURCE_FILTER = SourceFilter()

#: What `reindex_file` reads: everything but the two fields that dominate a `File` and
#: that a reindex recomputes anyway. It names what to leave out rather than what to
#: fetch because the `File` it builds from the result is a fresh object, which carries
#: no filter and so cannot be stopped from being written -- a field this read drops and
#: the copy below takes is a field written back as its default.
_REINDEX_SOURCE_FILTER = SourceFilter(excludes=["embeddings", "content"])


class FileSchedulingService:
    """Handles new files, stores them and schedules tasks."""

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    def __init__(
        self,
        file_repository: FileRepository,
        file_storage_service: LazyBytesService[FileStorageTag],
        task_scheduling_service: TaskSchedulingService,
        lazybytes_service: LazyBytesService[TempStorageTag],
    ):
        self._file_repository = file_repository
        self._file_storage_service = file_storage_service
        self._task_scheduling_service = task_scheduling_service
        self._lazybytes_service = lazybytes_service

    def index_file(
        self,
        full_name: str,
        file_content: FileStorageLazyBytes,
        source_id: str,
        parent_id: UUID | None,
        uploaded_datetime: datetime | None = None,
        recursion_depth: int = 0,
        max_recursion_depth: int = settings.indexing_max_recursion_depth,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ) -> File:
        """Schedule indexing of a file.

        Args:
            full_name: The full path/name of the file.
            file_content: LazyBytes handle pointing to file_storage_service (permanent).
            source_id: Source identifier for the file.
            parent_id: Optional parent file ID for nested files.
            uploaded_datetime: Timestamp to use as the file's upload time. Should be
                captured at dispatch time to preserve ordering when tasks run in
                parallel. Defaults to now() if not provided.
            recursion_depth: Nesting depth of this file within the attachment hierarchy.
                0 for root files, incremented by 1 for each level of attachment
                extraction. Used to enforce settings.indexing_max_recursion_depth limits.
            max_recursion_depth: Depth at which attachment extraction stops. A file whose
                recursion_depth has reached it is still indexed, but its attachments are
                left unextracted.
            priority: Priority of the resulting indexing tasks.

        Returns:
            The created File object.

        Note:
            file_content is expected to already be in file_storage_service.
            This method copies it to lazybytes_service for processing (disposable copy),
            while keeping file_content as the permanent storage_data reference.
        """
        logger.info("Scheduling indexing of file: '%s'", full_name)

        # file_content is already in file_storage_service (permanent storage)
        # Load from file_storage_service and copy to lazybytes_service (for processing)
        logger.info("Creating lazybytes copy for processing: '%s'", full_name)

        # Wrap data stream with hash and byte count tracking
        data_hash = CountingHash("sha256")
        data = iterhash(
            data_hash, self._file_storage_service.load_generator(file_content)
        )

        # Copy to lazybytes for processing (disposable copy)
        lazybytes_handle = self._lazybytes_service.from_generator(data)

        file = File(
            storage_data=file_content,
            full_name=FilePurePath(full_name),
            source=source_id,
            parent_id=parent_id,
            sha256=data_hash.hexdigest(),
            size=data_hash.bytes_count,
            # Aware, like every other writer of this field: it is an Elasticsearch
            # Date that gets ordered on, and a naive local timestamp from a box in
            # a non-UTC zone sorts wrongly against one that carries its offset.
            uploaded_datetime=uploaded_datetime or datetime.now(timezone.utc),
            recursion_depth=recursion_depth,
        )

        # deduplicate file -> do not index the same file twice
        deduplicated_file = self._file_repository.get_by_deduplication_fingerprint(
            file.deduplication_fingerprint
        )
        if deduplicated_file is not None:
            # duplicate found:
            # - delete uploaded raw file from permanent storage
            # - delete lazybytes copy
            # - deepen the duplicate's subtree if this request reaches further
            # - return duplicate
            logger.info("Deduplication of file: '%s'", full_name)
            self._file_storage_service.delete(file_content)
            self._lazybytes_service.delete(lazybytes_handle)
            self._deepen_deduplicated_file(
                deduplicated_file, max_recursion_depth, priority
            )
            return deduplicated_file

        self._file_repository.save(file)

        self._task_scheduling_service.index_file(
            file,
            lazybytes_handle,
            max_recursion_depth=max_recursion_depth,
            priority=priority,
        )

        return file

    def _deepen_deduplicated_file(
        self,
        deduplicated_file: File,
        max_recursion_depth: int,
        priority: IndexingPriority,
    ) -> None:
        """Re-index a deduplicated file whose own subtree stops short of this request.

        An attachment's deduplication fingerprint is deterministic, so a second
        indexing pass at a greater depth finds every already-extracted file here and
        would otherwise return without dispatching anything -- leaving the levels
        below it unbuilt. Re-indexing the duplicate with whatever depth is left over
        is what builds them.

        Args:
            deduplicated_file: The file this upload turned out to duplicate.
            max_recursion_depth: Absolute depth this request extracts to.
            priority: Band the request that found the duplicate was dispatched in. A
                browser upload is still somebody waiting, whether or not Loom already
                holds the bytes.
        """
        remaining_depth = max_recursion_depth - deduplicated_file.recursion_depth
        if not deduplicated_file.attachments_skipped or remaining_depth <= 0:
            return

        logger.info(
            "Deepening extraction of deduplicated file '%s' by %d level(s)",
            deduplicated_file.full_name,
            remaining_depth,
        )
        self.reindex_file(
            file_id=deduplicated_file.id_,
            additional_recursion_depth=remaining_depth,
            priority=priority,
        )

    def reindex_file(
        self,
        file_id: UUID,
        additional_recursion_depth: int,
        priority: IndexingPriority = IndexingPriority.MEDIUM,
    ):
        """Re-index an already indexed file.

        Args:
            file_id: Id of the file to re-index.
            additional_recursion_depth: How many levels of attachments to extract
                *below* this file. It is relative to the file's own recursion_depth,
                which a re-index preserves, so 0 re-indexes the file alone and 2
                extracts two further levels out of it.
            priority: Priority of the resulting indexing tasks.
        """
        old_file = self._file_repository.get_by_id(
            file_id, source_filter=_REINDEX_SOURCE_FILTER
        )
        if old_file is None:
            raise FileNotFoundException(f"Could not find file with id: {file_id}")

        # Create a new minimal file object (same pattern as index_file)
        storage_data = old_file.storage_data
        if storage_data is None:
            raise FileWithoutStorageDataException(
                f"Can not reindex file (id: {file_id}) with no storage data"
            )

        file = File(
            storage_data=storage_data,
            full_name=old_file.full_name,
            source=old_file.source,
            parent_id=old_file.parent_id,
            sha256=old_file.sha256,
            size=old_file.size,
            # Carried forward rather than defaulted: a reindex is not a re-upload.
            # `File.uploaded_datetime` defaults to now, and this document is saved over
            # the original id -- so without this the file's "uploaded" time becomes the
            # moment of reindexing. `reindex_lost_files.py` drives that unattended and
            # sorts on the very field it would rewrite, so a reindexed file jumps to
            # the front of every date-ordered view and date-histogram bucket.
            uploaded_datetime=old_file.uploaded_datetime,
            state="reindexing",
            reindex_count=old_file.reindex_count + 1,
            tags=old_file.tags,
            archives=old_file.archives,
            flagged=old_file.flagged,
            seen=old_file.seen,
            hidden=old_file.hidden,
            # A reindex re-extracts the file, not the subtree: the children keep their
            # documents, so a pass that extracts nothing must not drop what points at
            # them. `add_or_replace_attachment` replaces by name, so re-extraction
            # still updates the list. `attachments_skipped` is not carried with it --
            # defaulting it back to False here is the only thing that ever clears it.
            attachments=old_file.attachments,
            recursion_depth=old_file.recursion_depth,
        )
        # Preserve the original file ID
        file.es_meta.id = file_id

        # Save the minimal file
        self._file_repository.save(file)

        # Load file content and schedule indexing
        storage_data_stream = self._file_storage_service.load_generator(storage_data)
        lazybytes = self._lazybytes_service.from_generator(storage_data_stream)

        logger.info("Scheduling re-index of file '%s'", old_file.full_name)
        self._task_scheduling_service.index_file(
            file,
            lazybytes,
            max_recursion_depth=old_file.recursion_depth + additional_recursion_depth,
            priority=priority,
        )

    def translate_file(self, file_id: UUID):
        # update status
        file_to_translate = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_translate:
            raise FileNotFoundException("No file to translate found")

        logger.info("Scheduling translation of file '%s'", file_to_translate.full_name)
        self._task_scheduling_service.translate_files_by_id(file_id)

    def summarize_file(self, file_id: UUID, system_prompt: str | None = None):
        # update status
        file_to_summarize = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_summarize:
            raise FileNotFoundException("No file to summarize found")

        logger.info(
            "Scheduling summarization of file '%s'", file_to_summarize.full_name
        )
        self._task_scheduling_service.summarize_files_by_id(file_id, system_prompt)

    def describe_image(self, file_id: UUID, system_prompt: str | None = None):
        file_to_describe = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_describe:
            raise FileNotFoundException("No file to describe found")

        logger.info(
            "Scheduling image description of file '%s'", file_to_describe.full_name
        )
        self._task_scheduling_service.describe_image_by_id(file_id, system_prompt)

    def update_file(self, file_id: UUID, request: UpdateFileRequest):
        file = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file:
            raise FileNotFoundException("No file to hide found")
        self._task_scheduling_service.update_by_id(file_id, request)

    def add_tags(self, file_id: UUID, tags: list[Tag]):
        # Add Tags to File
        file_to_add_tag = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_add_tag:
            raise FileNotFoundException("No file to add tag found")
        self._task_scheduling_service.add_tag_to_file_by_id(file_id, tags)

    def remove_tag(self, file_id: UUID, tag: Tag):
        # Add Tags to File
        file_to_remove_tag = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_remove_tag:
            raise FileNotFoundException("No file to remove tag found")
        self._task_scheduling_service.remove_tag_from_file_by_id(file_id, tag)

    def remove_tags(self, file_id: UUID, tags: list[Tag]):
        # Remove Tags from File
        file_to_remove_tags = self._file_repository.get_by_id(
            file_id, source_filter=_DISPATCH_SOURCE_FILTER
        )
        if not file_to_remove_tags:
            raise FileNotFoundException("No file to remove tags found")
        self._task_scheduling_service.remove_tags_from_file_by_id(file_id, tags)
