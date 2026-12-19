import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Annotated, Any, List, Literal, cast
from uuid import UUID

from common.dependencies import (
    get_file_repository,
    get_file_storage_service,
    get_task_scheduling_service,
)
from common.file.file_repository import (
    HISTOGRAM_STAT_REGISTRY,
    MIME_SOURCE_FIELDS,
    PREVIEW_FIELDS_REGISTRY,
    TERMS_STAT_REGISTRY,
    Attachment,
    File,
    FileRepository,
    FlatPageRequest,
    MimeTypeGroup,
    Tag,
    TreePageRequest,
)
from common.file.file_statistics import (
    AvailableStat,
    Stat,
    UnknownStatError,
    require_stat,
)
from common.models.cursor_pagination import SearchAfterCursor
from common.models.es_repository import (
    InvalidSortFieldExceptions,
    PaginationParameters,
    SortDirection,
    SortingParameters,
    SourceFilter,
)
from common.services.lazybytes_service import (
    FileStorageLazyBytes,
    FileStorageLazyBytesService,
    LazyBytes,
)
from common.services.query_builder import (
    DEFAULT_PIT_KEEPALIVE,
    KeepAlive,
    QueryParameters,
)
from common.services.task_scheduling_service import (
    MAX_ADDITIONAL_RECURSION_DEPTH,
    IndexingPriority,
    TaskSchedulingService,
    UpdateFileRequest,
)
from common.settings import TREE_PATH_MAX_ELEMENT_COUNT, settings
from common.task_object.task_object import TaskRecord
from common.utils.pydantic_field_paths import traverse_attr_path
from common.utils.unique_list import unique_list
from elasticsearch import BadRequestError
from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from api.models.statistics_model import (
    GroupedHistogramStatisticsModel,
    TermsStatisticsModel,
)
from api.models.tree_model import (
    GetFilesTreeResponse,
    TreeDepthLimitsModel,
    TreeNodeModel,
)
from api.utils import get_content_disposition_header

logger = logging.getLogger(__name__)
FIELD_PREVIEW_LENGTH = 1000
MAX_ATTACHMENTS_PREVIEW = 20
# Longest tree cursor the endpoint accepts. A cursor is a child's full path, and
# these are virtual paths built from archive and attachment entry names, so the
# bound is generous rather than tight.
TREE_CURSOR_MAX_LENGTH = 4096


SOURCE_ID = "api-upload"

#: What a route that needs the document to be there, and next to nothing off it,
#: reads: a filter naming no field at all fetches the fields a `File` cannot be
#: validated without and stops there. `full_name` is one of them, so `short_name` and
#: `full_path` come with it.
_MINIMAL_SOURCE_FILTER = SourceFilter()

#: What `GET /{file_id}/download` reads on top of the minimum: the handle the bytes
#: are streamed through. The `short_name` and `size` of the reply headers come from
#: fields every read fetches anyway.
_FILE_DOWNLOAD_SOURCE_FILTER = SourceFilter(includes=["storage_data"])

#: What `GET /{file_id}/preview` reads whichever preview fields are asked for: every
#: field the response is built from outside the registry. The fields a registry entry
#: is read through are added per request by `_preview_source_filter`, because `content`
#: and `summary` are among them and `content` is capped at `TIKA_MAX_TEXT_SIZE`.
_PREVIEW_RESPONSE_SOURCE_FIELDS = [
    "parent_id",
    "tags",
    "flagged",
    "hidden",
    "seen",
    "content_truncated",
    "thumbnail_data",
    "thumbnail_total_frames",
    "attachments",
    "is_spam",
    "attachments_skipped",
    "detected_language",
    "state",
    *MIME_SOURCE_FIELDS,
]

#: What `GET /{file_id}` reads. Its `raw` field serialises whatever the document
#: happens to carry, so this names what to leave out rather than what to fetch.
#: `embeddings` is the one of `raw`'s own exclusions that dominates the document, and
#: the only one worth keeping out of the read -- the rest are read by other fields of
#: the response.
_FILE_DETAIL_SOURCE_FILTER = SourceFilter(excludes=["embeddings"])


def _preview_source_filter(requested_fields: list[str] | None) -> SourceFilter:
    """What one preview request reads.

    An include filter leaves out everything it does not name, so this is every field the
    response is built from together with the path behind each registry entry the request
    asked for. Deriving the registry half per request is what keeps the stored fields
    behind it -- `content`, `summary`, `translation.text` -- off the wire for a client
    that asked for none of them. The computed paths among them (`full_path`,
    `short_name`, `extension`) name nothing in `_source` and cost nothing, so they come
    along rather than being filtered out separately.
    """
    return SourceFilter(
        includes=unique_list(
            [
                *_PREVIEW_RESPONSE_SOURCE_FIELDS,
                *(
                    field.path
                    for field_id, field in PREVIEW_FIELDS_REGISTRY.items()
                    if requested_fields is None or field_id in requested_fields
                ),
            ]
        )
    )


router = APIRouter()

default_file_repository = Depends(get_file_repository)
default_file_storage_service = Depends(get_file_storage_service)
default_task_scheduling_service = Depends(get_task_scheduling_service)


@router.post("", status_code=202)
def upload_file(
    file: UploadFile,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    """Upload new file that will be processed by Loom.

    Returns immediately after storing the file and dispatching the indexing task. The
    file will be indexed asynchronously.
    """
    # Aware, not naive. This is indexed as an Elasticsearch Date and used for ordering,
    # and the crawler and the archive router write the same field -- two writers
    # disagreeing about what a bare timestamp means sort against each other wrongly.
    # This is the browser-upload path; the crawler (`s3_crawler.py`) is the
    # appliance's, and on a box with a stick in it that is the busier one.
    uploaded_at = datetime.now(timezone.utc)
    file_content = file_storage_service.from_file(file.file)

    task_scheduling_service.dispatch_index_file(
        full_name=file.filename if file.filename is not None else "",
        file_content=file_content,
        source_id=SOURCE_ID,
        parent_id=None,
        uploaded_datetime=uploaded_at,
        priority=IndexingPriority.INTERACTIVE_ACTION,
    )


class GetQueryResponse(BaseModel):
    query_id: str
    keep_alive: KeepAlive


class GetQuery(BaseModel):
    keep_alive: KeepAlive = DEFAULT_PIT_KEEPALIVE


@router.post("/query")
def get_query(
    query: Annotated[GetQuery, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetQueryResponse:
    query_id = file_repository.open_point_in_time(keep_alive=query.keep_alive)
    return GetQueryResponse(query_id=query_id, keep_alive=query.keep_alive)


class GetFilesFileEntry(BaseModel):
    file_id: UUID
    sort_field_value: str | None
    sort_id: list[Any] | None


class GetFilesResponse(BaseModel):
    files: list[GetFilesFileEntry]
    sort_by_field: str


class PitBoundQueryParameters(QueryParameters):
    """Query parameters for an endpoint whose pages have to agree with each other.

    ``query_id`` is optional on QueryParameters because most endpoints answer one
    question once and do not care which snapshot they read.  A paginated endpoint
    does: ``search_after`` resumes from literal sort values, which only keep their
    meaning inside the snapshot that produced them.  Requiring the point-in-time here
    makes the client open one (``POST /v1/files/query``) before it starts paging,
    rather than leaving it to find out that its pages disagree.
    """

    query_id: str


class GetFilesQuery(PitBoundQueryParameters, SortingParameters, PaginationParameters):
    pass


@router.get("")
def get_files(
    query: Annotated[GetFilesQuery, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFilesResponse:
    """Get files for a given query."""
    logger.info("Getting files with query: '%s'", query)
    try:
        result = list(
            file_repository.get_id_generator_by_query(
                query=query,
                sort_params=query,
                pagination_params=query,
            )
        )
    except InvalidSortFieldExceptions as e:
        raise HTTPException(status_code=400, detail=str(e.args)) from e
    except BadRequestError as e:
        # The sort field, the cursor and the search string all come from the
        # client, and Elasticsearch is the one that decides they do not go
        # together — a cursor is only meaningful for the sort it was issued for.
        # Reporting that as a server fault leaves the caller with a 500 for a
        # request only the caller can correct.
        logger.info("Elasticsearch rejected the query %s: %s", query, e)
        raise HTTPException(status_code=400, detail=e.message) from e
    current_query_file_resp = GetFilesResponse(
        files=list(
            map(
                lambda get_files_file_entry: GetFilesFileEntry(
                    file_id=get_files_file_entry.id_,
                    sort_field_value=get_files_file_entry.sort_value,
                    sort_id=get_files_file_entry.sort,
                ),
                result,
            )
        ),
        sort_by_field=query.sort_by_field,
    )
    return current_query_file_resp


class UpdateFilesRequest(BaseModel):
    query: QueryParameters
    request: UpdateFileRequest


@router.put("", status_code=202)
def update_files_by_query(
    update_files_model: UpdateFilesRequest,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_update(
        query=update_files_model.query, request=update_files_model.request
    )


class GetFilesCountResponse(BaseModel):
    total_files: int


@router.get("/count")
def get_files_count(
    query: Annotated[QueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFilesCountResponse:
    """Get files for a given query."""
    logger.info("Getting files with query: '%s'", query)
    total_files = file_repository.count_by_query(query=query)
    return GetFilesCountResponse(total_files=total_files)


class GetFilesTreeQuery(QueryParameters):
    node_path: str = "/"
    after: str | None = Field(
        default=None,
        max_length=TREE_CURSOR_MAX_LENGTH,
        description="Opaque cursor from a previous response's next_page_cursor,"
        " which is a child's full path. The bound is well above any path the"
        " indexer builds and keeps the descending cursor filter, whose clause"
        " count follows the cursor's last segment, off a caller-sized string.",
    )
    page_size: int = Field(
        default=TREE_PATH_MAX_ELEMENT_COUNT,
        description="How many children one page carries. Clamped by the repository"
        " to what a single tree-path aggregation can carry, rather than rejected:"
        " a client picks this from a control of its own, and a page size it offers"
        " above the ceiling must cost it a shorter page and not every tree request"
        " it makes.",
    )
    sort_direction: SortDirection = Field(
        default="asc",
        description="Byte order over the full child path, folders and files"
        " interleaved. A page fetched in one direction cannot be merged with one"
        " fetched in the other, so a client that flips it starts again.",
    )


@router.get("/tree")
def get_files_tree(
    query: Annotated[GetFilesTreeQuery, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFilesTreeResponse:
    """Get the direct children of node_path from the file tree.

    The `after` parameter is an opaque cursor from a previous response's
    `next_page_cursor` field and enables cursor-based pagination. A cursor is a bucket
    key rather than an offset, so `page_size` may change between pages; `sort_direction`
    may not.

    `page_size` is clamped to the aggregation's ceiling rather than validated against
    it, so a client whose own ceiling sits above the backend's pages shorter instead of
    failing.
    """
    logger.info("Get file tree node with query: '%s'", query)
    result = file_repository.get_full_paths_by_query(
        query=query,
        tree_node_directory_path=query.node_path,
        page=TreePageRequest(
            after=query.after,
            page_size=query.page_size,
            sort_direction=query.sort_direction,
        ),
    )
    return GetFilesTreeResponse(
        nodes=[
            TreeNodeModel.model_validate(node.model_dump()) for node in result.nodes
        ],
        next_page_cursor=result.next_page_cursor,
        root_stats=(
            TreeNodeModel.model_validate(result.root_stats.model_dump())
            if result.root_stats is not None
            else None
        ),
    )


class SearchByFilenameRequest(PitBoundQueryParameters):
    """Body of a search_by_filename page.

    A POST rather than a GET because of ``after``: a query parameter cannot hold a
    structure, and keeping the cursor a structure is what lets it travel as itself
    instead of as a string this endpoint has to encode and decode.
    """

    filename: str
    after: SearchAfterCursor | None = None


class SearchByFilenameResponse(BaseModel):
    """One page of a filename search.

    Separate from GetFilesTreeResponse because the two cursors are not the same kind
    of thing: the tree resumes from an aggregation bucket key, this resumes from a
    sort tuple.  total_count and count_relation only ever apply here.
    """

    nodes: list[TreeNodeModel]
    next_cursor: SearchAfterCursor | None = None
    total_count: int | None = None
    count_relation: str | None = None


@router.post("/search_by_filename")
def search_by_filename(
    request: SearchByFilenameRequest,
    file_repository: FileRepository = default_file_repository,
) -> SearchByFilenameResponse:
    """Search for files whose path contains the given filename string.

    Returns a flat paginated list of matching leaf files across the whole index. Pass a
    previous response's `next_cursor` back as `after` to fetch the next page, and the
    same `query_id` with it — every page of a run reads one index snapshot.
    """
    logger.info("Search by filename with request: '%s'", request)
    result = file_repository.get_flat_files_by_query(
        query=request,
        filename=request.filename,
        page=FlatPageRequest(after=request.after),
    )
    return SearchByFilenameResponse(
        nodes=[
            TreeNodeModel.model_validate(node.model_dump()) for node in result.nodes
        ],
        next_cursor=result.next_cursor,
        total_count=result.total_count,
        count_relation=result.count_relation,
    )


class GetFilesTreeSpineQuery(QueryParameters):
    full_path: str


@router.get("/tree/depth_limits")
def get_files_tree_depth_limits(
    query: Annotated[QueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> TreeDepthLimitsModel:
    """Report how deep this query's folder tree goes, on both axes.

    The folder view sizes its two depth controls from this, so that neither offers a
    setting the data cannot show a difference at.
    """
    logger.info("Get tree depth limits with query: '%s'", query)
    limits = file_repository.get_tree_depth_limits(query=query)
    return TreeDepthLimitsModel.model_validate(limits.model_dump())


@router.get("/tree/spine")
def get_files_tree_spine(
    query: Annotated[GetFilesTreeSpineQuery, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFilesTreeResponse:
    """Return one tree node per path segment from the root down to full_path.

    Useful for revealing a specific file in the folder tree without requiring the client
    to paginate through its parent folder's children.
    """
    result = file_repository.get_spine_by_path(
        query=query,
        full_path=query.full_path,
    )
    return GetFilesTreeResponse(
        nodes=[TreeNodeModel.model_validate(n.model_dump()) for n in result.nodes],
        next_page_cursor=None,
        root_stats=(
            TreeNodeModel.model_validate(result.root_stats.model_dump())
            if result.root_stats is not None
            else None
        ),
    )


@router.get("/stats/{registry_type}")
def get_available_stats_by_type(
    registry_type: Literal["terms", "histogram"],
) -> list[AvailableStat]:
    """List stat fields of a specific registry type (terms, histogram)."""
    if registry_type == "terms":
        return [
            AvailableStat(id=k, label=v.label) for k, v in TERMS_STAT_REGISTRY.items()
        ]
    return [
        AvailableStat(id=k, label=v.label) for k, v in HISTOGRAM_STAT_REGISTRY.items()
    ]


def _require_known_stat(
    registry: Mapping[str, Stat], value: str, argument: str
) -> None:
    """Reject a stat id the registry does not carry, as a 422 naming the valid ones."""
    try:
        require_stat(registry, value, argument)
    except UnknownStatError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class GetStatsQuery(QueryParameters):
    size: int = 5


@router.get("/stats/terms/{stat}")
def get_terms_stats(
    stat: str,
    query: Annotated[GetStatsQuery, Query()],
    file_repository: FileRepository = default_file_repository,
) -> TermsStatisticsModel:
    logger.info("Get %s stats with query: '%s'", stat, query)
    _require_known_stat(TERMS_STAT_REGISTRY, stat, "terms stat")
    stats = file_repository.get_stat_terms(query=query, stat=stat, size=query.size)
    return TermsStatisticsModel.from_terms_statistics(stats)


@router.get("/stats/histogram/{stat}")
def get_histogram_stats(
    stat: str,
    query: Annotated[QueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> TermsStatisticsModel:
    logger.info("Get %s histogram stats with query: '%s'", stat, query)
    _require_known_stat(HISTOGRAM_STAT_REGISTRY, stat, "histogram stat")
    stats = file_repository.get_stat_histogram(query=query, stat=stat)
    return TermsStatisticsModel.from_terms_statistics(stats)


@router.get("/stats/histogram/{stat}/grouped/{group_by}")
def get_histogram_stats_grouped(
    stat: str,
    group_by: str,
    query: Annotated[QueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GroupedHistogramStatisticsModel:
    _require_known_stat(TERMS_STAT_REGISTRY, group_by, "group_by")
    _require_known_stat(HISTOGRAM_STAT_REGISTRY, stat, "histogram stat")
    logger.info("Get %s grouped by %s stats with query: '%s'", stat, group_by, query)
    stats = file_repository.get_stat_histogram_grouped(
        query=query, stat=stat, group_by=group_by
    )
    return GroupedHistogramStatisticsModel.from_grouped_histogram_statistics(stats)


@router.put("/{file_id}", status_code=202)
def update_file(
    file_id: UUID,
    update_file_request: UpdateFileRequest,
    file_repository: FileRepository = default_file_repository,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    if file_repository.get_by_id(file_id, source_filter=_MINIMAL_SOURCE_FILTER) is None:
        raise HTTPException(status_code=404, detail="Invalid file")
    task_scheduling_service.update_by_id(file_id, update_file_request)


class RenderedFile(BaseModel):
    image_file_id: str | None = None
    office_pdf_file_id: str | None = None
    browser_pdf_file_id: str | None = None


class GetFileResponse(BaseModel):
    file_id: UUID
    highlight: dict[str, list[str]] | None
    content: str
    name: str
    full_path: str
    translation: str | None
    detected_language: str | None
    raw: str
    summary: str | None
    image_description: str | None
    type: str | None
    rendered_file: RenderedFile
    tasks: list[TaskRecord]

    @staticmethod
    def from_file(file: File):
        return GetFileResponse(
            file_id=file.id_,
            highlight=file.es_meta.highlight,
            content=str(file.content if file.content is not None else ""),
            name=str(file.short_name),
            full_path=str(file.full_path),
            translation=file.translation.text if file.translation else None,
            raw=file.model_dump_json(
                exclude={
                    "tasks",
                    "successful_task_names",
                    "retried_task_names",
                    "failed_task_names",
                    "embeddings",
                    "content",
                    "translation",
                    "attachments",
                },
                exclude_none=True,
                exclude_unset=True,
            ),
            summary=file.summary,
            image_description=file.image_description,
            type=file.magic_file_type,
            detected_language=file.detected_language,
            rendered_file=RenderedFile(
                image_file_id=service_id(file.rendered_file.image_data),
                browser_pdf_file_id=service_id(file.rendered_file.browser_pdf_data),
                office_pdf_file_id=service_id(file.rendered_file.office_pdf_data),
            ),
            tasks=file.tasks,
        )


def service_id(lb: FileStorageLazyBytes | None) -> str | None:
    if not lb:
        return None
    return lb.service_id


class PreviewField(BaseModel):
    id: str
    label: str


@router.get("/preview-fields")
def get_preview_fields() -> list[PreviewField]:
    """List available fields that can be requested in the file preview."""
    return [
        PreviewField(id=field_id, label=field.label)
        for field_id, field in PREVIEW_FIELDS_REGISTRY.items()
    ]


@router.get("/{file_id}")
def get_file(
    file_id: UUID,
    query: Annotated[QueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFileResponse:
    """Get file data of file file_id."""
    logger.info("Get file data of file with id %s", file_id)
    file = file_repository.get_by_id_with_query(
        id_=file_id,
        query=query,
        full_highlight_context=True,
        source_filter=_FILE_DETAIL_SOURCE_FILTER,
    )
    if file is None:
        raise HTTPException(status_code=404, detail="file not found")
    return GetFileResponse.from_file(file)


class PreviewFieldData(BaseModel):
    """Data for a single content field included in a file preview."""

    value: str
    is_truncated: bool = False


class GetFilePreviewResponse(BaseModel):
    file_id: UUID
    parent_id: UUID | None
    tags: list[Tag] = []
    flagged: bool
    hidden: bool
    seen: bool
    content_is_truncated: bool
    name: str  # short_name
    path: str  # full_path
    thumbnail_file_id: str | None
    thumbnail_total_frames: int | None
    attachments: list[Attachment] = []
    attachments_total_count: int = 0
    file_extension: str
    highlight: dict[str, list[str]] | None = {}
    is_spam: bool | None = False
    attachments_skipped: bool = False
    detected_language: str | None = None
    state: str
    mime_type: str | None = None
    mime_type_group: MimeTypeGroup | None = None
    # Generic fields: field_id -> PreviewFieldData.
    # Only the fields requested via the fields query param are included.
    # Omitting the param returns all available fields (backwards-compatible).
    fields: dict[str, PreviewFieldData] = {}


class PreviewQueryParameters(QueryParameters):
    """Extends QueryParameters with an optional field-selection list for previews."""

    fields: list[str] | None = None


@router.get("/{file_id}/preview")
def get_file_preview(
    file_id: UUID,
    query: Annotated[PreviewQueryParameters, Query()],
    file_repository: FileRepository = default_file_repository,
) -> GetFilePreviewResponse:
    """Get preview data of file.

    Pass ``fields`` to limit which fields are included in the response. Omit to return
    all available fields (backwards-compatible default). The ``highlight`` field is
    always returned regardless of ``fields``.
    """
    logger.info("get file preview data of file with id %s", file_id)
    file = file_repository.get_by_id_with_query(
        id_=file_id,
        query=query,
        full_highlight_context=False,
        source_filter=_preview_source_filter(query.fields),
    )
    if file is None:
        raise HTTPException(status_code=404, detail="file not found")

    def _want(field_id: str) -> bool:
        return query.fields is None or field_id in query.fields

    built_fields: dict[str, PreviewFieldData] = {}

    for field_id, field_spec in PREVIEW_FIELDS_REGISTRY.items():
        if not _want(field_id):
            continue

        obj = traverse_attr_path(file, field_spec.path)
        if obj is None:
            continue
        if isinstance(obj, list):
            parts_text = [str(v) for v in obj if v is not None]
            text = ", ".join(parts_text) if parts_text else ""
        else:
            text = str(obj)

        if not text:
            continue

        built_fields[field_id] = PreviewFieldData(
            value=text[:FIELD_PREVIEW_LENGTH],
            is_truncated=len(text) > FIELD_PREVIEW_LENGTH,
        )

    return GetFilePreviewResponse(
        file_id=file.id_,
        parent_id=file.parent_id,
        tags=file.tags,
        flagged=file.flagged,
        hidden=file.hidden,
        seen=file.seen,
        content_is_truncated=file.content_truncated,
        name=str(file.short_name),
        path=str(file.full_path),
        thumbnail_file_id=service_id(file.thumbnail_data),
        thumbnail_total_frames=file.thumbnail_total_frames,
        attachments=file.attachments[:MAX_ATTACHMENTS_PREVIEW],
        attachments_total_count=len(file.attachments),
        file_extension=str(file.extension),
        highlight=file.es_meta.highlight,
        is_spam=file.is_spam,
        attachments_skipped=file.attachments_skipped,
        detected_language=file.detected_language,
        state=file.state,
        mime_type=file.mime_type,
        mime_type_group=file.mime_type_group,
        fields=built_fields,
    )


@router.get("/{file_id}/thumbnail/{thumbnail_file_id}")
def get_thumbnail(
    file_id: UUID,
    thumbnail_file_id: str,
    file_repository: FileRepository = default_file_repository,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
) -> Response:
    """Get thumbnail of a file."""
    # The bytes come from `thumbnail_file_id`, not from the document: the read is here
    # to answer whether the file exists, and for the `short_name` of the reply header.
    file = file_repository.get_by_id(file_id, source_filter=_MINIMAL_SOURCE_FILTER)
    if file is None:
        raise HTTPException(status_code=404, detail="Invalid file")

    file_stream = file_storage_service.load_generator(
        cast(FileStorageLazyBytes, LazyBytes(service_id=thumbnail_file_id))
    )
    return StreamingResponse(
        content=file_stream,
        headers={
            **get_content_disposition_header(
                "inline", f"{file.short_name}.thumbnail.png"
            ),
        },
    )


@router.get("/{file_id}/rendered/{rendered_id}")
def get_rendered(
    file_id: UUID,
    rendered_id: str,
    file_repository: FileRepository = default_file_repository,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
) -> Response:
    """Get rendered version of a file."""
    # As in `get_thumbnail`: the bytes come from `rendered_id`, so the document is read
    # for its existence and its `short_name` alone.
    file = file_repository.get_by_id(file_id, source_filter=_MINIMAL_SOURCE_FILTER)
    if file is None:
        raise HTTPException(status_code=404, detail="Invalid file")

    file_stream = file_storage_service.load_generator(
        cast(FileStorageLazyBytes, LazyBytes(service_id=rendered_id))
    )
    return StreamingResponse(
        content=file_stream,
        headers={
            **get_content_disposition_header("inline", f"{file.short_name}.rendered"),
        },
    )


@router.post("/{file_id}/index", status_code=202)
def index_file(
    file_id: UUID,
    additional_recursion_depth: Annotated[
        int,
        Query(
            ge=0,
            le=MAX_ADDITIONAL_RECURSION_DEPTH,
            description="Levels of attachments to extract below this file, relative to"
            " its own recursion depth. 0 re-indexes the file alone. Defaults to the"
            " deployment's configured indexing_max_recursion_depth.",
        ),
    ] = settings.indexing_max_recursion_depth,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_reindex_file(
        file_id=file_id,
        additional_recursion_depth=additional_recursion_depth,
        priority=IndexingPriority.INTERACTIVE_ACTION,
    )


@router.post("/{file_id}/translate", status_code=202)
def translate_file(
    file_id: UUID,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_translate_file(file_id=file_id)


class SummarizeFileRequest(BaseModel):
    system_prompt: str | None = None


@router.post("/{file_id}/summarize", status_code=202)
def summarize_file(
    file_id: UUID,
    summarize_request: SummarizeFileRequest,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_summarize_file(
        file_id=file_id, system_prompt=summarize_request.system_prompt
    )


class ImageDescriptionFileRequest(BaseModel):
    system_prompt: str | None = None


@router.post("/{file_id}/image_description", status_code=202)
def image_description(
    file_id: UUID,
    image_description_request: ImageDescriptionFileRequest,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    """Describe image."""
    task_scheduling_service.dispatch_describe_image(
        file_id=file_id, system_prompt=image_description_request.system_prompt
    )


@router.get("/{file_id}/download", status_code=200)
def download_file(
    file_id: UUID,
    content_disposition: Literal["inline", "attachment"] = "attachment",
    file_repository: FileRepository = default_file_repository,
    file_storage_service: FileStorageLazyBytesService = default_file_storage_service,
) -> Response:
    file = file_repository.get_by_id(
        file_id, source_filter=_FILE_DOWNLOAD_SOURCE_FILTER
    )
    if file is None:
        raise HTTPException(status_code=404, detail="Invalid file")
    if file.storage_data is None:
        raise HTTPException(status_code=404, detail="File content not available")
    file_stream = file_storage_service.load_generator(file.storage_data)
    return StreamingResponse(
        content=file_stream,
        headers={
            **get_content_disposition_header(content_disposition, file.short_name),
            "Content-Length": str(file.size),
        },
    )


class AddTagsRequest(BaseModel):
    tags: List[Tag]


@router.post("/{file_id}/tags", status_code=202)
def add_tags(
    file_id: UUID,
    request: AddTagsRequest,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_add_tags_to_file(
        file_id=file_id, tags=request.tags
    )


@router.delete("/{file_id}/tags/{tag_to_remove}", status_code=202)
def delete_tag(
    file_id: UUID,
    tag_to_remove: Tag,
    task_scheduling_service: TaskSchedulingService = default_task_scheduling_service,
):
    task_scheduling_service.dispatch_remove_tag_from_file(
        file_id=file_id, tag=tag_to_remove
    )
