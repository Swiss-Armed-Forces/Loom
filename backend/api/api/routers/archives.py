import logging
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from common.archive.archive_repository import (
    ArchiveNote,
    ArchiveNotFoundException,
    ArchiveRepository,
)
from common.archive.archive_scheduling_service import ArchiveSchedulingService
from common.dependencies import (
    get_archive_repository,
    get_archive_scheduling_service,
    get_file_storage_service,
    get_task_scheduling_service,
)
from common.models.es_repository import SortingParameters
from common.services.encryption_service import FIXED_AES_KEY
from common.services.lazybytes_service import FileStorageLazyBytesService
from common.services.query_builder import QueryParameters
from common.services.task_scheduling_service import (
    ArchiveImportRequest,
    IndexingPriority,
    TaskSchedulingService,
    UpdateArchiveRequest,
)
from common.settings import settings
from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from api.models.archives_model import ArchivesModel
from api.routers.files import SOURCE_ID as FILE_UPLOAD_SOURCE_ID
from api.utils import get_content_disposition_header

# `files.py`'s own source id, deliberately reused rather than a second one of our own:
# a blob imported here that turns out not to be an archive is indexed as an ordinary
# file, and the Files view and its source facet are where the person who uploaded it
# will go looking. A distinct `api-archive-import` would put it somewhere nothing
# filters on.
ARCHIVE_IMPORT_SOURCE_ID = FILE_UPLOAD_SOURCE_ID

router = APIRouter()

logger = logging.getLogger(__name__)

default_archive_repository = Depends(get_archive_repository)
default_archive_scheduling_service = Depends(get_archive_scheduling_service)
default_file_storage_service = Depends(get_file_storage_service)
default_task_scheduling_service = Depends(get_task_scheduling_service)


class ArchiveCreatedResponse(BaseModel):
    """File id of the created archive."""

    archive_id: UUID


class ArchiveRequest(BaseModel):
    """Query to filter archives."""

    query: QueryParameters
    note: ArchiveNote | None = None


class EncryptionKeyResponse(BaseModel):
    encryption_key: str | None


@router.get("/encryption-key")
def get_encryption_key() -> EncryptionKeyResponse:
    """Return the archive encryption master key, or null when there is not a real one.

    Null means "this deployment was never given a key", which is not the same as "the
    field is unset": `Settings.parse_archive_enc_master_key` substitutes the published
    all-zero `FIXED_AES_KEY` for an absent value, so the field is never None and handing
    its hex back would present 64 zeros as if it were a secret. Anyone who exported an
    archive on that key and took this response as proof of encryption would be holding
    plaintext.
    """
    master_key = settings.archive_enc_master_key
    if master_key is None or master_key.key.get_secret_value() == FIXED_AES_KEY:
        return EncryptionKeyResponse(encryption_key=None)
    return EncryptionKeyResponse(encryption_key=master_key.key.get_secret_value().hex())


@router.get("")
def get_all_archives(
    archive_repository: ArchiveRepository = default_archive_repository,
) -> ArchivesModel:
    """Get all archives."""
    all_archives = list(
        archive_repository.get_generator_by_query(
            QueryParameters(
                query_id=archive_repository.open_point_in_time(), search_string="*"
            ),
            sort_params=SortingParameters(
                sort_by_field="created_at", sort_direction="desc"
            ),
        )
    )
    return ArchivesModel.from_archive_list(all_archives)


@router.post("", status_code=201)
def create_new_archive(
    archive_request: ArchiveRequest,
    archive_scheduling_service: ArchiveSchedulingService = default_archive_scheduling_service,
) -> ArchiveCreatedResponse:
    """Create a new archive containing all files that match the query."""
    archive = archive_scheduling_service.create_archive(
        query=archive_request.query, note=archive_request.note
    )

    return ArchiveCreatedResponse(archive_id=archive.id_)


class DownloadArchiveQuery(BaseModel):
    encrypted: bool = False


@router.get("/{archive_id}", status_code=200)
def download_archive(
    archive_id: UUID,
    query: Annotated[DownloadArchiveQuery, Query()],
    archive_repository: ArchiveRepository = default_archive_repository,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
) -> Response:
    """Download an archive by id."""
    archive = archive_repository.get_by_id(archive_id)
    if archive is None:
        raise HTTPException(status_code=404, detail="Invalid archive")
    if not query.encrypted:
        archive_file = archive.plain_file
        archive_name = archive.name
    else:
        archive_file = archive.encrypted_file
        archive_name = archive.name_encrypted
    storage_data = archive_file.storage_data
    if storage_data is None:
        raise HTTPException(status_code=500, detail="No storage data found")

    file_stream = file_storage_service.load_generator(storage_data)
    return StreamingResponse(
        content=file_stream,
        media_type="application/zip",
        headers={
            **get_content_disposition_header("attachment", archive_name),
            **(
                {"Content-Length": str(archive_file.size)}
                if archive_file.size is not None
                else {}
            ),
        },
    )


@router.post("/import", status_code=202)
def import_archive(
    file: UploadFile,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    """Import files from a loom archive (.zip or .loom).

    A blob that turns out not to be an importable archive is indexed as an ordinary file
    rather than discarded, which is why a name and a source travel with it -- see
    worker.create_archive.index_archive.
    """
    file_content = file_storage_service.from_file(file.file)
    task_scheduling_service.dispatch_index_archive(
        ArchiveImportRequest(
            file_content=file_content,
            full_name=file.filename if file.filename is not None else "",
            source_id=ARCHIVE_IMPORT_SOURCE_ID,
            # Aware, not naive: this is indexed as an Elasticsearch Date and ordered
            # on, and every other writer of the field -- `files.py`, the crawler, the
            # `File` default -- writes aware UTC, as does the reader that turns
            # `uploaded:TODAY` into a range (`query_builder.TimeTransformer`).
            uploaded_datetime=datetime.now(timezone.utc),
            # Sets the band of the import's own messages, and is what the plain-file
            # fallback indexes the blob in -- the likely outcome for somebody who
            # uploaded a zip Loom does not recognise as an archive.
            priority=IndexingPriority.INTERACTIVE_ACTION,
        )
    )


@router.put("/{archive_id}", status_code=202)
def update_archive(
    archive_id: UUID,
    update_archive_request: UpdateArchiveRequest,
    archive_scheduling_service: ArchiveSchedulingService = default_archive_scheduling_service,
):
    try:
        archive_scheduling_service.update_archive(archive_id, update_archive_request)
    except ArchiveNotFoundException as e:
        raise HTTPException(status_code=404, detail="Invalid archive") from e


@router.delete("/{archive_id}", status_code=202)
def delete_archive(
    archive_id: UUID,
    archive_scheduling_service: ArchiveSchedulingService = default_archive_scheduling_service,
):
    try:
        archive_scheduling_service.delete_archive(archive_id)
    except ArchiveNotFoundException as e:
        raise HTTPException(status_code=404, detail="Invalid archive") from e
