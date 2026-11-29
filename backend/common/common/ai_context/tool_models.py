"""Shared result types for AI tool calls."""

from enum import StrEnum
from typing import Annotated, Literal, NewType, Self
from uuid import UUID

from pydantic import BaseModel, Field

from common.file.file_repository import Tag
from common.file.file_statistics import GroupedHistogramStatistics, TermsStatistics
from common.models.cursor_pagination import SearchAfterCursor

CursorHandle = NewType("CursorHandle", str)
"""Stands in for a cursor in the agent's context.

A handle is a name, not a serialised cursor: the agent reads it out of a tool result and
passes it back on the next call, so it has to be a scalar it can echo.  The cursor it
names stays in the run's own state, which is what keeps the point-in-time id out of the
context the agent pays for.
"""


class ToolSource(BaseModel):
    """A file referenced by a tool call, with an optional citation text snippet."""

    file_id: UUID
    text: str = ""


class ToolResult(BaseModel):
    """Base for all tool results."""


class PaginatedToolResult(ToolResult):
    """Base for the paginated results the worker produces.

    Carries the cursor itself, which never leaves the backend: the API swaps it for a
    handle before the result reaches the agent.

    Cursors are tool-specific and query-specific — each one records the search that
    minted it and a digest of the arguments that defined the result set — so one that
    reaches the wrong search is rejected rather than silently paging unrelated results.
    """

    has_more: bool = False
    next_cursor: SearchAfterCursor | None = None


class PaginatedAgentResult(ToolResult):
    """Base for the paginated results the agent sees, with a handle for the cursor."""

    has_more: bool = False
    next_cursor: CursorHandle | None = None

    @classmethod
    def from_tool_result(
        cls, result: PaginatedToolResult, handle: CursorHandle | None
    ) -> Self:
        """Retype a worker result for the agent, the cursor replaced by its handle."""
        return cls(**result.model_dump(exclude={"next_cursor"}), next_cursor=handle)


class QuerySuggestion(BaseModel):
    query: str
    matching_docs: int
    max_score: float | None = None
    avg_score: float | None = None


class SuggestQueriesResult(ToolResult):
    candidates: list[QuerySuggestion]


class ExecuteQueryResultFile(BaseModel):
    file_id: str
    text: str
    score: float | None


class _ExecuteQueryFields(BaseModel):
    """Payload of an execute_query page, shared by both ends of the handle swap."""

    files: list[ExecuteQueryResultFile]
    total_count: int | None = None
    count_relation: str | None = None


class ExecuteQueryResult(_ExecuteQueryFields, PaginatedToolResult):
    """What the execute_query task returns."""


class ExecuteQueryAgentResult(_ExecuteQueryFields, PaginatedAgentResult):
    """What the execute_query tool returns to the agent."""


class FileFieldInfo(BaseModel):
    name: str
    description: str


class GetFileResult(ToolResult):
    file_id: str
    full_path: str
    available_fields: list[FileFieldInfo]


class GetFileFieldResult(ToolResult):
    """One field of a file.

    ``truncated`` says the field is longer than ``value``, which then holds its leading
    characters. The remainder is not reachable through this tool.
    """

    file_id: str
    field: str
    value: str
    truncated: bool = False


class RagChunk(BaseModel):
    """A document chunk retrieved and used by the RAG pipeline."""

    file_id: UUID
    text: str


class RagSearchResult(ToolResult):
    answer: str
    chunks: list[RagChunk] = Field(default_factory=list)


class SummarizeFileResult(ToolResult):
    file_id: str
    summary: str


class TranslateFileResult(ToolResult):
    file_id: str
    translation: str


class DescribeImageResult(ToolResult):
    file_id: str
    description: str


class FolderEntry(BaseModel):
    full_path: str
    is_file: bool
    file_count: int
    file_id: str | None = None


class _ListFolderContentsFields(BaseModel):
    """Payload of a list_folder_contents page, shared by both ends of the handle
    swap."""

    folder_path: str
    entries: list[FolderEntry]


class ListFolderContentsResult(_ListFolderContentsFields, PaginatedToolResult):
    """What the list_folder_contents task returns."""


class ListFolderContentsAgentResult(_ListFolderContentsFields, PaginatedAgentResult):
    """What the list_folder_contents tool returns to the agent."""


class FilenameSearchEntry(BaseModel):
    full_path: str
    file_id: str


class _SearchByFilenameFields(BaseModel):
    """Payload of a search_by_filename page, shared by both ends of the handle swap."""

    query: str
    # Echoed back so the agent can repeat it unchanged on the next page: the cursor is
    # bound to it, and a page asked for with a different one is rejected.
    search_string: str = "*"
    files: list[FilenameSearchEntry]
    total_count: int | None = None
    count_relation: str | None = None


class SearchByFilenameResult(_SearchByFilenameFields, PaginatedToolResult):
    """What the search_by_filename task returns."""


class SearchByFilenameAgentResult(_SearchByFilenameFields, PaginatedAgentResult):
    """What the search_by_filename tool returns to the agent."""


class TermsStatisticsResult(TermsStatistics, ToolResult):
    """One statistic over every file a query matched.

    The same aggregation the facet panel reads, so a tool answer and the chart beside it
    agree.  ``others_count`` is the summed document count of the value buckets not
    returned, which is what tells a truncated top-N from a complete list.

    ``result_kind`` says which of the two statistics shapes this is, so the caller reads
    the answer off the payload rather than off the arguments it sent.
    """

    result_kind: Literal["terms"] = "terms"

    @classmethod
    def from_statistics(cls, statistics: TermsStatistics) -> "TermsStatisticsResult":
        """Retype a repository statistic as the result the tool returns."""
        return cls(
            stat=statistics.stat,
            key=statistics.key,
            data=statistics.data,
            total_no_of_files=statistics.total_no_of_files,
            others_count=statistics.others_count,
            min_value=statistics.min_value,
            max_value=statistics.max_value,
        )


class GroupedStatisticsResult(GroupedHistogramStatistics, ToolResult):
    """A histogram statistic cross-tabulated by the values of a terms stat."""

    result_kind: Literal["grouped"] = "grouped"

    @classmethod
    def from_statistics(
        cls, statistics: GroupedHistogramStatistics
    ) -> "GroupedStatisticsResult":
        """Retype a repository statistic as the result the tool returns."""
        return cls(
            stat=statistics.stat,
            group_by=statistics.group_by,
            key=statistics.key,
            histogram_type=statistics.histogram_type,
            data=statistics.data,
            total_no_of_files=statistics.total_no_of_files,
            min_value=statistics.min_value,
            max_value=statistics.max_value,
        )


StatisticsToolResult = Annotated[
    TermsStatisticsResult | GroupedStatisticsResult,
    Field(discriminator="result_kind"),
]
"""Either shape get_histogram_statistics answers with, told apart by the payload."""


class CountFilesResult(ToolResult):
    """How many files a query matches, counted exactly.

    ``query_string`` echoes what was counted, folder scope excluded: the scope is a
    separate argument and the agent passes it back unchanged.
    """

    query_string: str
    count: int


class AddTagsToFileResult(ToolResult):
    file_id: str
    tags_added: list[Tag]


class UpdateFileResult(ToolResult):
    """The flags one file now carries, limited to those the call set.

    A flag the call left alone is reported as None rather than as its current value:
    the write is a partial update and only names what it changed.
    """

    file_id: str
    seen: bool | None = None
    flagged: bool | None = None
    hidden: bool | None = None


class BulkEnrichmentAction(StrEnum):
    """A query-scoped action that spends an LLM call per matched file."""

    SUMMARIZE = "summarize"
    TRANSLATE = "translate"
    DESCRIBE_IMAGES = "describe_images"


class BulkMetadataAction(StrEnum):
    """A query-scoped action that writes metadata on every matched file."""

    ADD_TAGS = "add_tags"
    REMOVE_TAGS = "remove_tags"
    UPDATE_FILES = "update_files"


BulkAction = BulkEnrichmentAction | BulkMetadataAction


class BulkApprovalRequest(BaseModel):
    """What the user is asked to approve before a bulk action is dispatched.

    This travels as the metadata of a pydantic-ai approval request, which the AG-UI
    adapter hands to the frontend as the interrupt that pauses the run. It carries the
    impact of the call rather than its arguments, because the number of files a query
    turns out to match is the only part the user cannot work out for themselves.

    ``approval_id`` names the one dispatch this answer buys. The backend mints it per
    request and spends it when the approved call dispatches, so an answer covers that
    request and nothing else; it is of no interest to the person answering and the
    frontend does not show it.
    """

    approval_id: UUID
    action: BulkAction
    query_string: str
    matched_files: int


class BulkDispatchResult(ToolResult):
    """A bulk action that has been queued.

    ``matched_files`` is what the preview counted, not a number of finished files: the
    work runs in the background and outlives the agent run that started it.
    """

    action: BulkAction
    query_string: str
    matched_files: int
    state: Literal["queued"] = "queued"
