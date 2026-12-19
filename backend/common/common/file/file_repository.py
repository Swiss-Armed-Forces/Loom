# pylint: disable=too-many-lines
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import (
    Annotated,
    Any,
    Callable,
    Generator,
    Literal,
    NamedTuple,
    Protocol,
    Sequence,
    TypeVar,
    cast,
)
from uuid import UUID

from elasticsearch.dsl import (
    A,
    Agg,
    Boolean,
    Date,
    DenseVector,
    InnerDoc,
    Keyword,
    Long,
    MetaField,
    Nested,
    Object,
    Q,
    Query,
    Search,
    Text,
)
from elasticsearch.dsl.response import Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
)
from pydantic_core import core_schema

from common.file.file_statistics import (
    BooleanTermsStat,
    DateHistogramStat,
    GroupedHistogramStatistics,
    GroupedStatisticsEntry,
    HistogramStat,
    NumberHistogramStat,
    PreviewableField,
    Stat,
    StatisticsEntry,
    TermsStat,
    TermsStatistics,
    UnknownStatError,
    discover_preview_fields,
    discover_stats,
    require_stat,
)
from common.messages.pubsub_service import PubSubService
from common.models.cursor_pagination import SearchAfterCursor
from common.models.es_repository import (
    BaseEsRepository,
    PaginationParameters,
    SortDirection,
    SortingParameters,
    SourceFilter,
)
from common.services.lazybytes_service import FileStorageLazyBytes
from common.services.query_builder import (
    SEARCH_FIELD_ALIASES,
    QueryBuilder,
    QueryParameters,
)
from common.settings import TREE_PATH_MAX_ELEMENT_COUNT, settings
from common.task_object.task_object import RepositoryTaskObject, _EsTaskDocument
from common.utils.lucene import escape_lucene_regexp
from common.utils.unique_list import unique_list

logger = logging.getLogger(__name__)

PATH_SEPARATOR = "/"
PATH_ROOT = "//"
# Where full_path.keyword sits in the sort tuple get_flat_files_by_query sorts on.
# Elasticsearch appends its own tiebreaker behind it when a point-in-time is attached,
# so the tuple is longer than the sort clause but never shorter.
_FLAT_FILES_PATH_SORT_POSITION = 1
#: What a kNN hit's ``_source`` carries, and the extension point for the path: a
#: consumer of `KnnSearchEmbedding` that needs a further field of the file names it
#: here rather than reading the default the search left behind. `embeddings` and
#: `content` are the two fields that dominate a `File`, and neither is read on this
#: path. `tags` is what `auto_tag_file` ranks on; `short_name`, which it logs, comes
#: from `full_name`, which every read fetches anyway.
KNN_FILE_SOURCE_FILTER = SourceFilter(includes=["tags"])
KNN_CANDIDATES_FACTOR = 5  # how many more candidates to select for KNN per shared
# Longest `yara_tags` term Elasticsearch indexes. `YaraTag` is deliberately unbounded:
# Lucene refuses a keyword term over 32,766 bytes outright, and `ignore_malformed` does
# not cover that, so one absurd rule identifier would fail the whole File write for
# every file it matched. Over the bound the term is left out of the index and the value
# still goes to `_source`, which is where the file view reads it. This is far above any
# rule name written to be read - the original YARA caps an identifier at 128 characters
# - so what it drops is a generated name, not a facet anyone filters on.
YARA_TAG_IGNORE_ABOVE = 256


class FileRepositoryException(Exception):
    pass


class FileNotFoundException(FileRepositoryException):
    pass


class FileWithoutStorageDataException(FileRepositoryException):
    pass


class Embedding(BaseModel):
    """One embedded text fragment.

    Every producer computes the vector and the text together, so a vectorless embedding
    is not a degraded embedding but a bug. `vector` is therefore required: a read that
    does not carry one raises a `ValidationError` instead of validating into a document
    the persister can write back with the vector erased.
    """

    vector: list[float]
    text: str


class KnnSearchEmbedding(BaseModel):
    """One chunk a kNN clause reached, with the file it belongs to.

    ``file`` is partial: the search fetches the fields named by
    ``KNN_FILE_SOURCE_FILTER`` and nothing else, so every other field holds its default
    and the object cannot be written.  A consumer that needs a field outside that filter
    adds it to the filter rather than reading a default.
    """

    file_id: UUID
    file: File
    file_score: float
    text_score: float
    text: str


class KnnChunkKey(NamedTuple):
    """What makes two kNN results the same chunk.

    A chunk is identified by its text within its file: the nested embedding carries no
    id of its own, and the same text in two files is two chunks. Every caller that
    searches with several vectors has to fold the repeats
    `get_embedding_generator_by_knn` documents, so the key they fold on is defined
    once here.
    """

    file_id: UUID
    text: str

    @staticmethod
    def of(embedding: KnnSearchEmbedding) -> "KnnChunkKey":
        return KnnChunkKey(file_id=embedding.file_id, text=embedding.text)


class _EsEmbedding(InnerDoc):
    vector = DenseVector(dims=settings.llm.embedding.dimensions, similarity="cosine")
    text = Text(term_vector="with_positions_offsets")


class Secret(BaseModel):
    line_number: int
    secret: str


class _EsSecret(InnerDoc):
    line_number = Long()
    secret = Text(term_vector="with_positions_offsets")


class TranslatedLanguage(BaseModel):
    """A document rendered into `pipeline.translate_target`.

    Carries the text alone: the target is a deployment-wide setting and the source
    language is never asked for, so there is nothing else about a translation to record.
    """

    text: Annotated[
        str, PreviewableField(id="translation_preview", label="Translation")
    ]


class _EsTranslatedLanguage(InnerDoc):
    text = Text(term_vector="with_positions_offsets")


class _EsLazyBytes(InnerDoc):
    embedded_data = Keyword()
    service_id = Keyword()


class RenderedFile(BaseModel):
    image_data: FileStorageLazyBytes | None = None
    office_pdf_data: FileStorageLazyBytes | None = None
    browser_pdf_data: FileStorageLazyBytes | None = None


class _EsRenderedFile(InnerDoc):
    image_data = Object(_EsLazyBytes)
    office_pdf_data = Object(_EsLazyBytes)
    browser_pdf_data = Object(_EsLazyBytes)


TAG_LEN_MIN = 1
TAG_LEN_MAX = 25
Tag = Annotated[str, StringConstraints(min_length=TAG_LEN_MIN, max_length=TAG_LEN_MAX)]
# For a caller that has to name at least one tag. A tool declaring this rejects an
# empty list while validating its arguments, so neither the single-file nor the bulk
# tagging tool carries a guard of its own.
Tags = Annotated[list[Tag], Field(min_length=1)]

# Unbounded, unlike `Tag`: a YARA rule name is written by whoever wrote the rule and
# yara-x puts no limit on an identifier's length, so a bound here would reject the scan
# result of a file the rule legitimately matched rather than shorten a tag. `Tag` is
# bounded because it bounds what a person types into the user-facing `tags` field.
YaraTag = str


class TikaMeta(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    dc_title: Annotated[str | list[str] | None, PreviewableField(label="Title")] = (
        Field(default=None, alias="dc:title", description="Document or email title")
    )
    dc_description: Annotated[
        str | list[str] | None, PreviewableField(label="Description")
    ] = Field(default=None, alias="dc:description", description="Document description")
    dc_subject: Annotated[
        str | list[str] | None,
        TermsStat(keyword=True),
        PreviewableField(label="Subject"),
    ] = Field(
        default=None,
        alias="dc:subject",
        description="Document subject or email subject line",
    )
    dc_creator: Annotated[
        str | list[str] | None,
        TermsStat(keyword=True),
        PreviewableField(label="Creator"),
    ] = Field(
        default=None, alias="dc:creator", description="Document author or creator"
    )
    dcterms_created: Annotated[
        datetime | list[datetime] | None,
        DateHistogramStat(),
        PreviewableField(label="Created"),
    ] = Field(
        default=None, alias="dcterms:created", description="Document creation date"
    )
    dcterms_modified: Annotated[
        datetime | list[datetime] | None,
        DateHistogramStat(),
        PreviewableField(label="Modified"),
    ] = Field(
        default=None,
        alias="dcterms:modified",
        description="Document last modification date",
    )

    pdf_producer: Annotated[str | list[str] | None, TermsStat(keyword=True)] = Field(
        default=None, alias="pdf:producer"
    )
    pdf_docinfo_producer: str | list[str] | None = Field(
        default=None, alias="pdf:docinfo:producer"
    )
    pdf_docinfo_creator: str | list[str] | None = Field(
        default=None, alias="pdf:docinfo:creator"
    )
    pdf_docinfo_creator_tool: Annotated[
        str | list[str] | None, TermsStat(keyword=True)
    ] = Field(default=None, alias="pdf:docinfo:creator_tool")
    pdf_docinfo_created: Annotated[
        datetime | list[datetime] | None, DateHistogramStat()
    ] = Field(default=None, alias="pdf:docinfo:created")
    pdf_docinfo_modified: Annotated[
        datetime | list[datetime] | None, DateHistogramStat()
    ] = Field(default=None, alias="pdf:docinfo:modified")
    pdf_docinfo_keywords: str | list[str] | None = Field(
        default=None, alias="pdf:docinfo:keywords"
    )
    pdf_docinfo_title: str | list[str] | None = Field(
        default=None, alias="pdf:docinfo:title"
    )

    message_from: Annotated[
        str | list[str] | None, TermsStat(keyword=True), PreviewableField(label="From")
    ] = Field(
        default=None,
        alias="Message-From",
        description="Email sender (full From header)",
    )
    message_from_name: Annotated[str | list[str] | None, TermsStat(keyword=True)] = (
        Field(default=None, alias="Message:From-Name")
    )
    message_from_email: Annotated[str | list[str] | None, TermsStat(keyword=True)] = (
        Field(default=None, alias="Message:From-Email")
    )
    message_to: Annotated[
        str | list[str] | None, TermsStat(keyword=True), PreviewableField(label="To")
    ] = Field(
        default=None,
        alias="Message-To",
        description="Email primary recipients (To header)",
    )
    message_to_name: Annotated[str | list[str] | None, TermsStat(keyword=True)] = Field(
        default=None, alias="Message:To-Name"
    )
    message_to_email: Annotated[str | list[str] | None, TermsStat(keyword=True)] = (
        Field(default=None, alias="Message:To-Email")
    )
    message_cc: Annotated[
        str | list[str] | None, TermsStat(keyword=True), PreviewableField(label="Cc")
    ] = Field(default=None, alias="Message-Cc", description="Email CC recipients")
    message_bcc: Annotated[str | list[str] | None, TermsStat(keyword=True)] = Field(
        default=None, alias="Message-Bcc"
    )

    meta_last_author: Annotated[str | list[str] | None, TermsStat(keyword=True)] = (
        Field(default=None, alias="meta:last-author")
    )
    content_type: Annotated[str | list[str] | None, TermsStat(keyword=True)] = Field(
        default=None, alias="Content-Type"
    )


class _EsTikaMeta(InnerDoc):
    dc_title = Text(multi=True, fields={"keyword": Keyword()})
    dc_description = Text(multi=True, fields={"keyword": Keyword()})
    dc_subject = Text(multi=True, fields={"keyword": Keyword()})
    dc_creator = Text(multi=True, fields={"keyword": Keyword()})
    dcterms_created = Date(multi=True)
    dcterms_modified = Date(multi=True)

    pdf_producer = Text(multi=True, fields={"keyword": Keyword()})
    pdf_docinfo_producer = Text(multi=True, fields={"keyword": Keyword()})
    pdf_docinfo_creator = Text(multi=True, fields={"keyword": Keyword()})
    pdf_docinfo_creator_tool = Text(multi=True, fields={"keyword": Keyword()})
    pdf_docinfo_created = Date(multi=True)
    pdf_docinfo_modified = Date(multi=True)
    pdf_docinfo_keywords = Text(multi=True, fields={"keyword": Keyword()})

    message_from = Text(multi=True, fields={"keyword": Keyword()})
    message_from_name = Text(multi=True, fields={"keyword": Keyword()})
    message_from_email = Text(multi=True, fields={"keyword": Keyword()})
    message_to = Text(multi=True, fields={"keyword": Keyword()})
    message_to_name = Text(multi=True, fields={"keyword": Keyword()})
    message_to_email = Text(multi=True, fields={"keyword": Keyword()})
    message_cc = Text(multi=True, fields={"keyword": Keyword()})
    message_bcc = Text(multi=True, fields={"keyword": Keyword()})

    meta_last_author = Text(multi=True, fields={"keyword": Keyword()})
    content_type = Text(multi=True, fields={"keyword": Keyword()})


class Attachment(BaseModel):
    id: UUID
    name: str


class _EsAttachment(InnerDoc):
    id = Keyword()
    name = Keyword()


class FilePurePath(PurePosixPath):
    """File path - behaves like PurePosixPath but works with Pydantic."""

    @classmethod
    def __get_pydantic_core_schema__(cls, _: Any, __):

        return core_schema.no_info_after_validator_function(
            cls,
            core_schema.union_schema(
                [
                    core_schema.is_instance_schema(cls),
                    core_schema.str_schema(),
                ]
            ),
            # spellchecker:off
            serialization=core_schema.plain_serializer_function_ser_schema(
                str,
                return_schema=core_schema.str_schema(),
            ),
            # spellchecker:on
        )


MimeTypeGroup = Literal[
    "application",
    "audio",
    "font",
    "haptics",
    "image",
    "message",
    "model",
    "multipart",
    "text",
    "video",
]


class File(RepositoryTaskObject):
    state: Annotated[str, TermsStat()] = "started"

    storage_data: FileStorageLazyBytes | None = None

    content: Annotated[str | None, PreviewableField(label="Content")] = Field(
        default=None, description="Full extracted text content of the document"
    )
    content_truncated: Annotated[bool, BooleanTermsStat()] = False
    attachments_skipped: Annotated[bool, BooleanTermsStat()] = False
    full_name: FilePurePath

    @computed_field  # type: ignore[misc]
    @property
    def deduplication_fingerprint(self) -> str:
        file_data_hash = hashlib.sha256()
        file_data_hash.update(str(self.full_name).encode())
        file_data_hash.update(self.sha256.encode())
        return file_data_hash.hexdigest()

    @computed_field(  # type: ignore[misc]
        description="Full file path including data source prefix,"
        " e.g. '//api-upload/docs/report.pdf'"
    )
    @property
    def full_path(self) -> Annotated[FilePurePath, PreviewableField(label="File Path")]:
        if isinstance(self.full_name, str):
            return FilePurePath(f"//{self.source}/{self.full_name}")
        full_name_str = str(self.full_name)
        # Filenames that already start with "//" are stored as the literal
        # full_path (e.g. "//api-upload/dir/file.txt" set by the tree tests).
        # Return them as-is so the source prefix is not doubled.
        if full_name_str.startswith("//"):
            return self.full_name
        # Strip any leading slash(es) to prevent pathlib's / operator from
        # treating full_name as an absolute path and silently dropping the
        # source prefix. "lstrip" covers both "/" and "//" that slipped through.
        return FilePurePath(f"//{self.source}/{full_name_str.lstrip('/')}")

    @computed_field  # type: ignore[misc]
    @property
    def parent_path(self) -> Annotated[str, TermsStat()]:
        return str(self.full_path.parent)

    @computed_field  # type: ignore[misc]
    @property
    def path_depth(self) -> Annotated[int, NumberHistogramStat(label="Path Depth")]:
        """How many levels below the tree's virtual root this file sits.

        Derived rather than stored, so it cannot drift from the path it
        describes. POSIX reads the leading `//` of a full path as one root
        component, so dropping that single part counts exactly the levels the
        folder tree draws: `//source/docs/report.pdf` is three.
        """
        return len(self.full_path.parts) - 1

    @computed_field(  # type: ignore[misc]
        description="File name without the directory path, e.g. 'report.pdf'"
    )
    @property
    def short_name(self) -> Annotated[str, PreviewableField(label="File Name")]:
        return self.full_name.name

    @computed_field(  # type: ignore[misc]
        description="File extension including the leading dot,"
        " e.g. '.pdf', '.eml', '.docx'"
    )
    @property
    def extension(
        self,
    ) -> Annotated[str, TermsStat(), PreviewableField(label="Extension")]:
        return self.full_name.suffix

    source: Annotated[str, TermsStat()] = Field(
        description="Name of the data source the file was imported from,"
        " e.g. 'api-upload' or 'crawler/bucket-name'"
    )
    parent_id: UUID | None = None
    sha256: str
    uploaded_datetime: Annotated[datetime, DateHistogramStat()] = Field(
        # Aware, like every explicit writer of this field: it is indexed as an
        # Elasticsearch Date and ordered on, so a naive local timestamp sorts
        # inconsistently against one that carries its offset.
        default_factory=lambda: datetime.now(timezone.utc),
        description="Date and time the file was indexed by Loom",
    )
    size: Annotated[int, NumberHistogramStat(label="File Size (bytes)")] = Field(
        description="File size in bytes"
    )
    reindex_count: Annotated[int, NumberHistogramStat(label="Reindex Count")] = 0
    thumbnail_data: FileStorageLazyBytes | None = None
    thumbnail_total_frames: Annotated[
        int | None, NumberHistogramStat(label="Frame Count")
    ] = None
    rendered_file: RenderedFile = RenderedFile()
    tags: Annotated[list[Tag], TermsStat()] = Field(
        default_factory=list,
        description="User-assigned labels for organizing and filtering files",
    )
    magic_file_type: Annotated[str | None, TermsStat()] = Field(
        default=None, description="File MIME type or format detected by libmagic"
    )
    magic_mime_type_group: Annotated[
        MimeTypeGroup | None, TermsStat(label="Media type (Magic)")
    ] = None
    detected_language: Annotated[
        str | None, TermsStat(), PreviewableField(label="Language")
    ] = Field(default=None, description="Detected language of the document content")
    translation: TranslatedLanguage | None = None
    is_spam: Annotated[bool | None, BooleanTermsStat()] = Field(
        default=None, description="Whether the email was classified as spam"
    )
    tika_file_type: Annotated[str | None, TermsStat()] = None
    tika_mime_type_group: Annotated[
        MimeTypeGroup | None, TermsStat(label="Media type (Tika)")
    ] = None
    archives: Annotated[list[str], TermsStat()] = []
    tika_meta: TikaMeta = Field(default_factory=TikaMeta)
    tika_handled_by: Annotated[str | None, TermsStat()] = None
    tika_degradation_reasons: Annotated[
        list[str], TermsStat(label="Tika Degradation Reason")
    ] = Field(
        default_factory=list,
        description=(
            "Why tika did not parse this file: one summary line per failure collected "
            "while the pipeline degraded to the fallback extractors"
        ),
    )
    attachments: list[Attachment] = []
    recursion_depth: Annotated[int, NumberHistogramStat(label="Recursion Depth")] = 0
    summary: Annotated[str | None, PreviewableField(label="Summary")] = Field(
        default=None, description="AI-generated summary of the document"
    )
    image_description: Annotated[
        str | None, PreviewableField(label="Image Description")
    ] = Field(default=None, description="AI-generated description of image content")
    # The bulk of the document: one vector of `llm.embedding.dimensions` floats per
    # text chunk, which for a file at the Tika text cap is thousands of them. Reaches
    # no client from any endpoint, and is read back only by the persister writing a
    # document whole.
    #
    # An empty array is stored by Elasticsearch as no value at all, so a file with no
    # embeddings and a read that left the array out come back byte-identically. What
    # makes an object safe to write is therefore the `SourceFilter` the read stamped on
    # it, not anything observable about this field.
    embeddings: list[Embedding] = []
    trufflehog_secrets: list[Secret] | None = None
    ripsecrets_secrets: list[Secret] | None = None
    yara_tags: Annotated[
        list[YaraTag] | None,
        TermsStat(label="YARA Rules"),
        PreviewableField(label="YARA Rules"),
    ] = Field(
        default=None,
        description=(
            "Names of the YARA rules the file's original bytes matched. Empty where"
            " the file was scanned and nothing matched; `yara_scanned` is what says"
            " whether it was scanned at all"
        ),
    )
    # The scanned-or-not bit, which `yara_tags` cannot carry on its own: Elasticsearch
    # stores an empty array as no value, so "scanned, and nothing matched" would be
    # written and read back byte-identically to a file nothing ever looked at. A
    # boolean survives, and makes the two states separable in a query rather than only
    # in a raw document.
    yara_scanned: Annotated[bool | None, BooleanTermsStat(label="YARA Scanned")] = (
        Field(
            default=None,
            description=(
                "Whether the file's original bytes were scanned with the configured"
                " YARA rules. None where no scan reached a verdict"
            ),
        )
    )
    flagged: Annotated[bool, BooleanTermsStat()] = Field(
        default=False, description="Whether the file has been flagged by a user"
    )
    seen: Annotated[bool, BooleanTermsStat()] = Field(
        default=False, description="Whether the file has been marked as read/seen"
    )

    @property
    def mime_type(self) -> str | None:
        """Combined MIME type: tika preferred, magic as fallback."""
        return self.tika_file_type or self.magic_file_type

    @property
    def mime_type_group(self) -> MimeTypeGroup | None:
        """Combined group: tika preferred, magic as fallback."""
        return self.tika_mime_type_group or self.magic_mime_type_group

    @field_validator("tags")
    @classmethod
    def unique_tags(cls, tags: list[Tag]) -> list[Tag]:
        return unique_list(tags)

    @field_validator("archives")
    @classmethod
    def unique_archives(cls, archives: list[str]) -> list[str]:
        return unique_list(archives)


class _EsFile(_EsTaskDocument):
    storage_data = Object(_EsLazyBytes)
    content = Text(
        term_vector="with_positions_offsets",
        fields={
            "ngram": Text(
                term_vector="with_positions_offsets", analyzer="ngram_analyzer"
            ),
        },
    )
    content_truncated = Boolean()
    attachments_skipped = Boolean()
    full_name = Text(fields={"keyword": Keyword()})
    full_path = Text(
        fielddata=True,
        fields={
            "tree": Text(
                analyzer="path_analyzer",
                fielddata=True,
            ),
            "keyword": Keyword(),
        },
    )
    parent_path = Keyword()
    short_name = Text(fields={"keyword": Keyword()})
    extension = Keyword()
    source = Keyword()
    parent_id = Keyword()
    sha256 = Keyword()
    uploaded_datetime = Date()
    size = Long()
    reindex_count = Long()
    thumbnail_data = Object(_EsLazyBytes)
    thumbnail_total_frames = Long()
    rendered_file = Object(_EsRenderedFile)
    tags = Keyword(multi=True)
    magic_file_type = Keyword()
    magic_mime_type_group = Keyword()
    detected_language = Keyword()
    translation = Object(_EsTranslatedLanguage)
    is_spam = Boolean()
    tika_file_type = Keyword()
    tika_mime_type_group = Keyword()
    archives = Keyword(multi=True)
    tika_meta = Object(_EsTikaMeta)
    tika_handled_by = Keyword()
    tika_degradation_reasons = Keyword(multi=True)
    attachments = Object(_EsAttachment, multi=True)
    recursion_depth = Long()
    path_depth = Long()
    summary = Text(
        term_vector="with_positions_offsets",
        fields={
            "ngram": Text(
                term_vector="with_positions_offsets", analyzer="ngram_analyzer"
            ),
        },
    )
    image_description = Text(
        term_vector="with_positions_offsets",
        fields={
            "ngram": Text(
                term_vector="with_positions_offsets", analyzer="ngram_analyzer"
            ),
        },
    )
    embeddings = Nested(_EsEmbedding)
    trufflehog_secrets = Object(_EsSecret, multi=True)
    ripsecrets_secrets = Object(_EsSecret, multi=True)
    yara_tags = Keyword(multi=True, ignore_above=YARA_TAG_IGNORE_ABOVE)
    yara_scanned = Boolean()
    flagged = Boolean()
    seen = Boolean()

    class Meta:  # pylint: disable=too-few-public-methods
        dynamic_templates = MetaField(
            [
                {
                    "strings": {
                        "match_mapping_type": "string",
                        "mapping": {
                            "type": "text",
                            "term_vector": "with_positions_offsets",
                            "fields": {"keyword": {"type": "keyword"}},
                        },
                    }
                }
            ]
        )

    class Index:  # pylint: disable=too-few-public-methods

        name = "file"
        settings = {
            "number_of_shards": settings.es_number_of_shards,
            "number_of_replicas": settings.es_number_of_replicas,
            # tika_meta produces a lot of sub fields:
            # hence, we have to increase the limit here
            # ref: https://www.elastic.co/guide/en/elasticsearch/reference/master/mapping-settings-limit.html  # noqa: E501, B950 # pylint: disable=line-too-long
            "index.mapping.total_fields.limit": 9999999,
            "index.max_ngram_diff": 3,
            "analysis": {
                "analyzer": {
                    "ngram_analyzer": {"tokenizer": "ngram"},
                    "path_analyzer": {"tokenizer": "path"},
                },
                "tokenizer": {
                    "ngram": {
                        "type": "ngram",
                        "min_gram": 6,
                        "max_gram": 6,
                        "token_chars": ["letter", "digit", "symbol", "punctuation"],
                    },
                    "path": {
                        "type": "path_hierarchy",
                    },
                },
            },
        }


# The detector fields a tree bucket needs in its `_source` to describe a leaf's type.
MIME_SOURCE_FIELDS: list[str] = [
    "magic_file_type",
    "magic_mime_type_group",
    "tika_file_type",
    "tika_mime_type_group",
]


class MimeFields(NamedTuple):
    """A file's MIME type and group, resolved across the two detectors."""

    mime_type: str | None
    mime_type_group: MimeTypeGroup | None


def read_source_field(source: Any, field: str) -> Any:
    """Read one field out of an ES `_source`, tolerating a document that lacks it.

    A document indexed before a field existed simply does not carry it, and neither
    detector is guaranteed to have run.
    """
    try:
        return source[field]
    except (AttributeError, KeyError, TypeError):
        return None


def resolve_mime_fields(read: Callable[[str], Any]) -> MimeFields:
    """Apply the same precedence as `File.mime_type`: tika first, magic as fallback.

    The reader is passed in because the two callers hold different things - an ES
    `_source` mapping in the aggregation path, an `_EsFile` hit in the flat path.
    """
    return MimeFields(
        mime_type=read("tika_file_type") or read("magic_file_type"),
        mime_type_group=read("tika_mime_type_group") or read("magic_mime_type_group"),
    )


class TreePathsNode(BaseModel):
    """A node in the file path tree.

    Attributes:
        full_path: Absolute path of the node (directory or file).
        file_count: Total number of descendant files under this path.
        file_id: Set only when the node is a leaf file (not a directory).
        unseen_count: Number of unseen descendant files, excluding the node
            itself when is_unseen is True.
        is_unseen: Whether the file at this node is unseen (leaf nodes only).
        flagged_count: Number of flagged descendant files, excluding the node
            itself when is_flagged is True.
        is_flagged: Whether the file at this node is flagged (leaf nodes only).
        direct_children_count: Number of direct-child nodes under this node.
        mime_type: MIME type of the file at this node (leaf nodes only).
        mime_type_group: MIME group of the file at this node (leaf nodes only).
        recursion_depth: How many containers this file was extracted out of, 0
            for a file that came straight from the data source. Reported by the
            flat filename search only, which returns bare leaves with no tree
            around them; the tree derives nesting from its own structure.
    """

    full_path: FilePurePath
    file_count: int
    file_id: str | None = None
    unseen_count: int = 0
    is_unseen: bool = False
    flagged_count: int = 0
    is_flagged: bool = False
    direct_children_count: int = 0
    mime_type: str | None = None
    mime_type_group: MimeTypeGroup | None = None
    recursion_depth: int = 0


#: Most ``term`` clauses the descending cursor filter spends on naming the prefix
#: siblings of its cursor. One clause per character of the cursor's last segment
#: would make the clause count a property of an unvalidated string, and
#: Elasticsearch rejects a ``bool`` past ``indices.query.bool.max_clause_count``.
TREE_CURSOR_PREFIX_CLAUSE_MAX = 32


class TreePageRequest(BaseModel):
    """How one page of a directory listing is cut.

    Attributes:
        after: Bucket key to resume after, from a previous page's
            ``next_page_cursor``, or None for the first page.
        page_size: Maximum number of children on the page.  Clamped to
            ``TREE_PATH_MAX_ELEMENT_COUNT``, which is what one tree-path
            aggregation can carry.
        sort_direction: Which way the children are ordered — byte order over the
            full child path, folders and files interleaved.  The cursor is a
            bucket key rather than an offset, so pages of different *sizes*
            stitch together, but a page fetched in one direction cannot be merged
            with one fetched in the other.
    """

    after: str | None = None
    page_size: int = TREE_PATH_MAX_ELEMENT_COUNT
    sort_direction: SortDirection = "asc"


class FlatPageRequest(BaseModel):
    """How one page of the flat file listing is cut.

    The browse counterpart of ``TreePageRequest``: same shape, because the two
    methods are the same mechanism and one browse page size must not mean two
    different things.  The cursor differs — a flat page resumes from a
    ``search_after`` tuple rather than from a bucket key — and there is no
    direction to choose, since relevance leads the sort.

    Attributes:
        after: Cursor from a previous page's ``next_cursor``, or None for the
            first page.
        page_size: Maximum number of distinct paths on the page.  Clamped to
            ``TREE_PATH_MAX_ELEMENT_COUNT``.
    """

    after: SearchAfterCursor | None = None
    page_size: int = TREE_PATH_MAX_ELEMENT_COUNT


class TreeDepthLimits(BaseModel):
    """How deep a tree built from the current query actually goes.

    What the folder view's two limits can usefully be set to is a property of the
    indexed data, not a constant: a flat corpus has no fourth path level to
    hide, and one with no attachments has nothing to hide inside a file.

    Attributes:
        max_path_depth: Deepest node measured in path segments below the
            virtual root, so the root's own children are at 1.
        max_extraction_depth: Deepest `recursion_depth` in the result set — how
            many containers the most deeply extracted file came out of.
    """

    max_path_depth: int
    max_extraction_depth: int


class TreePathsResult(BaseModel):
    """Result of a paginated tree path query.

    Attributes:
        nodes: The tree path nodes for this page.
        next_page_cursor: Aggregation bucket key to resume after, or None when all
            pages have been returned.  A plain key, not a SearchAfterCursor: callers
            that need one bound to their query wrap it themselves.
        root_stats: Aggregate counts for the virtual root node (total files,
            unseen and flagged across the whole query).  Only populated when
            the request targets the root path (``tree_node_directory_path="/"``).
    """

    nodes: list[TreePathsNode]
    next_page_cursor: str | None = None
    root_stats: TreePathsNode | None = None
    total_count: int | None = None
    count_relation: str | None = None


class FlatFilesResult(BaseModel):
    """Result of a paginated flat file query.

    Attributes:
        nodes: The leaf file nodes for this page.
        next_cursor: Where the next page resumes, or None when all pages have been
            returned.  A cursor, not a key: only a caller handing it to an HTTP
            client encodes it.
    """

    nodes: list[TreePathsNode]
    next_cursor: SearchAfterCursor | None = None
    total_count: int | None = None
    count_relation: str | None = None


class _DirectoryBucketPage(NamedTuple):
    """One page of direct-children aggregation buckets.

    Attributes:
        buckets: The buckets to turn into nodes, cursor duplicates removed.
        next_cursor: Bucket key to resume after, or None when the directory has
            been fully listed.
    """

    buckets: list[Any]
    next_cursor: str | None


# `elasticsearch-dsl` only exports AttrDict-based dynamic wrappers, so we define
# our own types to facilitate code completion.
class TypedNestedHitMeta(Protocol):  # pylint: disable=too-few-public-methods
    score: float | None


class TypedNestedHit(Protocol):  # pylint: disable=too-few-public-methods
    text: str
    meta: TypedNestedHitMeta


TERMS_STAT_REGISTRY = discover_stats(File, TermsStat)
HISTOGRAM_STAT_REGISTRY = discover_stats(File, HistogramStat)
PREVIEW_FIELDS_REGISTRY = discover_preview_fields(File)

# Distinct group values the terms sub-aggregation inside a grouped histogram returns
# when the caller names no width.  Capped here so the call sites stay in sync; raise
# this value to expose more groups.
GROUP_SUB_AGG_SIZE = 100

_StatT = TypeVar("_StatT", bound=Stat)


class FileRepository(BaseEsRepository[_EsFile, File]):
    # The file index is what SEARCH_FIELD_ALIASES is a vocabulary for, so a name a
    # search string accepts here is a name this sort accepts.
    _sort_field_aliases = SEARCH_FIELD_ALIASES

    def __init__(
        self,
        query_builder: QueryBuilder,
        pubsub_service: PubSubService,
        search_factory: (
            Callable[[QueryParameters, bool, bool], Search[_EsFile]] | None
        ) = None,
    ):
        super().__init__(query_builder, pubsub_service)
        self._search_factory = search_factory

    def _get_search_by_query(
        self,
        query: QueryParameters,
        full_highlight_context: bool = False,
        with_highlight: bool = True,
    ) -> Search[_EsFile]:
        if self._search_factory is not None:
            return self._search_factory(query, full_highlight_context, with_highlight)
        return super()._get_search_by_query(
            query, full_highlight_context, with_highlight
        )

    @property
    def _object_type(self) -> type[File]:
        return File

    @property
    def _document_type(self) -> type[_EsFile]:
        return _EsFile

    @staticmethod
    def _bucket_key(bucket: Any) -> str:
        """Return the display key for a date-histogram bucket."""
        return str(
            bucket["key_as_string"]
            if hasattr(bucket, "key_as_string")
            else bucket["key"]
        )

    @staticmethod
    def get_aggr(
        result: Response[_EsFile], key_nest: list[str], default: Any = 0
    ) -> Any:
        """Accesses nested aggregate data from a response object."""
        res: Any = result.aggregations
        for key in key_nest:
            if key not in res:
                return default
            res = res[key]
        # there's no case right now where we want null/None instead of default values right now.
        # this also prevents dataclass validation errors for int since None != 0
        return res if res is not None else default

    @staticmethod
    def _stat_definition(
        registry: Mapping[str, _StatT], value: str, argument: str
    ) -> _StatT:
        """Look a stat id up, as the exception this repository's callers expect."""
        try:
            return require_stat(registry, value, argument)
        except UnknownStatError as exc:
            raise FileRepositoryException(str(exc)) from exc

    def get_stat_terms(
        self, query: QueryParameters, stat: str, size: int = 5
    ) -> TermsStatistics:
        defn = self._stat_definition(TERMS_STAT_REGISTRY, stat, "terms stat")
        agg_name = f"all_{stat.replace('.', '_')}"

        search = self._get_search_by_query(query=query)
        search = search[0:0]  # do not fetch hits
        search = search.extra(track_total_hits=True)
        search.aggs.metric(
            agg_name, "terms", field=stat, size=size, **self._missing_bucket(defn)
        )

        result = self._execute_search_with_query(search=search, query=query)

        others_count = int(self.get_aggr(result, [agg_name, "sum_other_doc_count"], 0))
        stats = TermsStatistics(
            stat=stat,
            data=[],
            total_no_of_files=result.hits.total.value,  # type: ignore[attr-defined]
            others_count=others_count,
            key=stat,
        )
        for bucket in self.get_aggr(result, [agg_name, "buckets"], []):
            name = str(bucket["key"])
            if defn.transform is not None:
                name = defn.transform(name)
            stats.data.append(
                StatisticsEntry(name=name, hits_count=int(bucket["doc_count"]))
            )
        return stats

    def get_stat_histogram(self, query: QueryParameters, stat: str) -> TermsStatistics:
        stat_defn = self._stat_definition(
            HISTOGRAM_STAT_REGISTRY, stat, "histogram stat"
        )
        if isinstance(stat_defn, DateHistogramStat):
            return self._get_stat_date_histogram(query, stat)
        return self._get_stat_number_histogram(query, stat)

    def _get_stat_date_histogram(
        self, query: QueryParameters, stat: str
    ) -> TermsStatistics:
        agg_name = f"all_{stat.replace('.', '_')}"

        search = self._get_search_by_query(query=query)
        search = search[0:0]  # do not fetch hits
        search.aggs.metric("total_no_of_files", "value_count", field=stat)
        search.aggs.metric(agg_name, "auto_date_histogram", field=stat, buckets=24)
        search.aggs.metric("min_val", "min", field=stat)
        search.aggs.metric("max_val", "max", field=stat)

        result = self._execute_search_with_query(search=search, query=query)

        min_val = self.get_aggr(result, ["min_val", "value"], default=None)
        max_val = self.get_aggr(result, ["max_val", "value"], default=None)

        stats = TermsStatistics(
            stat=stat,
            data=[],
            total_no_of_files=self.get_aggr(
                result, ["total_no_of_files", "value"], default=0
            ),
            key=stat,
            min_value=float(min_val) if min_val is not None else None,
            max_value=float(max_val) if max_val is not None else None,
        )
        for bucket in self.get_aggr(result, [agg_name, "buckets"], []):
            stats.data.append(
                StatisticsEntry(
                    name=self._bucket_key(bucket), hits_count=int(bucket["doc_count"])
                )
            )
        return stats

    @staticmethod
    def _missing_bucket(defn: TermsStat) -> dict[str, str]:
        """The ``missing`` parameter a terms aggregation on ``defn`` takes.

        Elasticsearch rejects a non-boolean ``missing`` value on a boolean field, so a
        boolean stat passes none and files carrying no value are absent rather than
        counted under ``(none)``.
        """
        return {} if isinstance(defn, BooleanTermsStat) else {"missing": "(none)"}

    def _grouped_entry(
        self,
        bucket: Any,
        name: str,
        hits_count: int,
        sub_agg_name: str,
        terms_defn: TermsStat,
    ) -> GroupedStatisticsEntry:
        """One histogram bucket with its terms sub-aggregation read out.

        ``sum_other_doc_count`` is carried along with the groups: a sub-aggregation is a
        top-N of its own, and a breakdown that does not say what it left out reads as
        the whole of the bucket.
        """
        if sub_agg_name not in bucket:
            return GroupedStatisticsEntry(name=name, groups={}, hits_count=hits_count)
        sub_agg = bucket[sub_agg_name]
        groups: dict[str, int] = {}
        for sub_bucket in sub_agg["buckets"]:
            group_name = str(sub_bucket["key"])
            if terms_defn.transform is not None:
                group_name = terms_defn.transform(group_name)
            groups[group_name] = int(sub_bucket["doc_count"])
        return GroupedStatisticsEntry(
            name=name,
            groups=groups,
            hits_count=hits_count,
            others_count=(
                int(sub_agg["sum_other_doc_count"])
                if "sum_other_doc_count" in sub_agg
                else 0
            ),
        )

    def get_stat_histogram_grouped(
        self,
        query: QueryParameters,
        stat: str,
        group_by: str,
        group_size: int = GROUP_SUB_AGG_SIZE,
    ) -> GroupedHistogramStatistics:
        stat_defn = self._stat_definition(
            HISTOGRAM_STAT_REGISTRY, stat, "histogram stat"
        )
        self._stat_definition(TERMS_STAT_REGISTRY, group_by, "terms stat")
        if isinstance(stat_defn, DateHistogramStat):
            return self._get_stat_date_histogram_grouped(
                query, stat, group_by, group_size
            )
        return self._get_stat_number_histogram_grouped(
            query, stat, group_by, group_size
        )

    def _get_stat_date_histogram_grouped(
        self, query: QueryParameters, stat: str, group_by: str, group_size: int
    ) -> GroupedHistogramStatistics:
        terms_defn = TERMS_STAT_REGISTRY[group_by]

        agg_name = f"grouped_{stat.replace('.', '_')}"
        sub_agg_name = f"by_{group_by.replace('.', '_')}"

        search = self._get_search_by_query(query=query)
        search = search[0:0]
        search.aggs.metric("total_no_of_files", "value_count", field=stat)
        search.aggs.metric(agg_name, "auto_date_histogram", field=stat, buckets=24)
        search.aggs[agg_name].metric(
            sub_agg_name,
            "terms",
            field=group_by,
            size=group_size,
            **self._missing_bucket(terms_defn),
        )
        search.aggs.metric("min_val", "min", field=stat)
        search.aggs.metric("max_val", "max", field=stat)

        result = self._execute_search_with_query(search=search, query=query)

        min_val = self.get_aggr(result, ["min_val", "value"], default=None)
        max_val = self.get_aggr(result, ["max_val", "value"], default=None)

        grouped = GroupedHistogramStatistics(
            stat=stat,
            group_by=group_by,
            key=stat,
            histogram_type="date",
            data=[],
            total_no_of_files=self.get_aggr(result, ["total_no_of_files", "value"], 0),
            min_value=float(min_val) if min_val is not None else None,
            max_value=float(max_val) if max_val is not None else None,
        )
        for bucket in self.get_aggr(result, [agg_name, "buckets"], []):
            grouped.data.append(
                self._grouped_entry(
                    bucket,
                    self._bucket_key(bucket),
                    int(bucket["doc_count"]),
                    sub_agg_name,
                    terms_defn,
                )
            )
        return grouped

    def _get_stat_number_histogram(
        self, query: QueryParameters, stat: str
    ) -> TermsStatistics:
        agg_name = f"all_{stat.replace('.', '_')}"

        # First query: get min + max + count to compute interval
        search = self._get_search_by_query(query=query)
        search = search[0:0]
        search.aggs.metric("min_val", "min", field=stat)
        search.aggs.metric("max_val", "max", field=stat)
        search.aggs.metric("total_no_of_files", "value_count", field=stat)

        result = self._execute_search_with_query(search=search, query=query)
        min_val = self.get_aggr(result, ["min_val", "value"], default=None)
        max_val = self.get_aggr(result, ["max_val", "value"], default=None)
        total = int(self.get_aggr(result, ["total_no_of_files", "value"], default=0))

        if min_val is None or max_val is None:
            return TermsStatistics(
                stat=stat,
                data=[],
                total_no_of_files=total,
                key=stat,
                min_value=None,
                max_value=None,
            )

        if min_val == max_val:
            return TermsStatistics(
                stat=stat,
                data=[StatisticsEntry(name=str(min_val), hits_count=total)],
                total_no_of_files=total,
                key=stat,
                min_value=float(min_val),
                max_value=float(max_val),
            )

        interval = max(1, round((max_val - min_val) / 24))

        # Second query: histogram aggregation with computed interval
        search2 = self._get_search_by_query(query=query)
        search2 = search2[0:0]
        search2.aggs.metric(agg_name, "histogram", field=stat, interval=interval)

        result2 = self._execute_search_with_query(search=search2, query=query)

        stats = TermsStatistics(
            stat=stat,
            data=[],
            total_no_of_files=total,
            key=stat,
            min_value=float(min_val),
            max_value=float(max_val),
        )
        for bucket in self.get_aggr(result2, [agg_name, "buckets"], []):
            stats.data.append(
                StatisticsEntry(
                    name=str(bucket["key"]), hits_count=int(bucket["doc_count"])
                )
            )
        return stats

    def _get_stat_number_histogram_grouped(
        self, query: QueryParameters, stat: str, group_by: str, group_size: int
    ) -> GroupedHistogramStatistics:
        terms_defn = TERMS_STAT_REGISTRY[group_by]

        agg_name = f"grouped_{stat.replace('.', '_')}"

        # First query: get min + max + count to compute interval
        search = self._get_search_by_query(query=query)
        search = search[0:0]
        search.aggs.metric("min_val", "min", field=stat)
        search.aggs.metric("max_val", "max", field=stat)
        search.aggs.metric("total_no_of_files", "value_count", field=stat)

        result = self._execute_search_with_query(search=search, query=query)
        min_val = self.get_aggr(result, ["min_val", "value"], default=None)
        max_val = self.get_aggr(result, ["max_val", "value"], default=None)
        total = int(self.get_aggr(result, ["total_no_of_files", "value"], default=0))

        if min_val is None or max_val is None:
            return GroupedHistogramStatistics(
                stat=stat,
                group_by=group_by,
                key=stat,
                histogram_type="number",
                data=[],
                total_no_of_files=total,
                min_value=None,
                max_value=None,
            )

        if min_val == max_val:
            # All documents share the same value — single bucket.
            # Run a flat terms aggregation to get the group breakdown.
            search = self._get_search_by_query(query=query)
            search = search[0:0]
            search.aggs.metric(
                "groups",
                "terms",
                field=group_by,
                size=group_size,
                **self._missing_bucket(terms_defn),
            )
            return GroupedHistogramStatistics(
                stat=stat,
                group_by=group_by,
                key=stat,
                histogram_type="number",
                data=[
                    self._grouped_entry(
                        self._execute_search_with_query(
                            search=search, query=query
                        ).aggregations,
                        str(min_val),
                        total,
                        "groups",
                        terms_defn,
                    )
                ],
                total_no_of_files=total,
                min_value=float(min_val),
                max_value=float(max_val),
            )

        # Second query: histogram + terms sub-aggregation
        search = self._get_search_by_query(query=query)
        search = search[0:0]
        search.aggs.metric(
            agg_name,
            "histogram",
            field=stat,
            interval=max(1, round((max_val - min_val) / 24)),
        )
        search.aggs[agg_name].metric(
            f"by_{group_by.replace('.', '_')}",
            "terms",
            field=group_by,
            size=group_size,
            **self._missing_bucket(terms_defn),
        )

        result2 = self._execute_search_with_query(search=search, query=query)

        grouped = GroupedHistogramStatistics(
            stat=stat,
            group_by=group_by,
            key=stat,
            histogram_type="number",
            data=[],
            total_no_of_files=total,
            min_value=float(min_val),
            max_value=float(max_val),
        )
        for bucket in self.get_aggr(result2, [agg_name, "buckets"], []):
            grouped.data.append(
                self._grouped_entry(
                    bucket,
                    str(bucket["key"]),
                    int(bucket["doc_count"]),
                    f"by_{group_by.replace('.', '_')}",
                    terms_defn,
                )
            )
        return grouped

    def get_all_tags(self) -> list[str]:
        """Get all tags in the database."""
        search = self._document_type.search(using=self._elasticsearch)
        tags_aggregation: Agg[_EsFile] = A(
            "terms", field="tags", order={"_key": "asc"}, size=1_000
        )
        search.aggs.bucket("all_tags", tags_aggregation)
        search = search[0:0]  # do not fetch hits
        result = search.execute()  # pylint: disable=no-member

        all_tags: list[str] = []
        for tag in result.aggregations.all_tags.buckets:
            all_tags.append(cast(str, tag.key))
        return all_tags

    def _knn_embeddings_from_hit(
        self, hit: _EsFile
    ) -> Generator[KnnSearchEmbedding, None, None]:
        """Expand one top-level kNN hit into one embedding per inner hit.

        The kNN response already carries the file document in the hit's ``_source``, so
        the file is restored once here and shared by every embedding yielded for this
        hit.  Fetching it per inner hit instead would issue one Elasticsearch GET per
        embedding *per file*.

        The shared file is the partial object ``KNN_FILE_SOURCE_FILTER`` describes.
        """
        file = self._document_to_object(hit, source_filter=KNN_FILE_SOURCE_FILTER)
        file_score = hit.meta.score if hit.meta.score is not None else 0.0

        # Each result contains hits for every embedding we passed into the kNN search.
        for _query_name, inner_hit_response in hit.meta.inner_hits.items():
            inner_hit_response = cast(Response[TypedNestedHit], inner_hit_response)
            for nested_hit in inner_hit_response.hits:
                yield KnnSearchEmbedding(
                    file_id=UUID(hit.meta.id),
                    file=file,
                    file_score=file_score,
                    text_score=(
                        nested_hit.meta.score
                        if nested_hit.meta.score is not None
                        else 0.0
                    ),
                    text=nested_hit.text,
                )

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    def get_embedding_generator_by_knn(
        self,
        query: QueryParameters,
        embedding_vectors: Sequence[Sequence[float]],
        files_k: int,
        chunks_per_file: int,
        pagination_params: PaginationParameters | None = None,
        sort_params: SortingParameters | None = None,
    ) -> Generator[KnnSearchEmbedding, None, None]:
        """Search with each embedding as its own kNN clause and yield the chunks
        reached.

        The two bounds are separate decisions and are spent on different axes, so one
        clause yields at most ``files_k * chunks_per_file`` embeddings and a caller
        passing several vectors gets that many times over, overlap included: a file near
        two vectors is returned by both clauses, carrying one inner-hits group per clause
        that reached it. A caller that ranks on the result has to fold those repeats
        itself -- both callers do, each by the key its own stage is about.

        ``file_score`` is the top-level hit score, which Elasticsearch computes by
        *summing* the contribution of every kNN clause that matched the file, so a file
        several vectors agree on carries a proportionally higher one. That consensus
        weighting is the point of passing several vectors, and it only exists because
        ``track_scores`` is set below.

        The hits carry only the ``_source`` fields ``KNN_FILE_SOURCE_FILTER`` names.
        The index keeps the chunk vectors inside ``_source``
        (``exclude_source_vectors=false``) so the persister can write documents back
        intact, and a search that returned them would ship megabytes per hit.

        A point-in-time is attached where the search runs rather than here, which is the
        only place that knows whether there is one: a scan opens one for itself, and a
        caller asking for a single page needs none.  ``pit: {"id": null}`` against the
        no-index a snapshot search runs on is a 400 rather than a search without one.

        Args:
            files_k: How many files one embedding may reach. Also sets
                ``num_candidates``, the depth each shard explores before narrowing to
                those files.
            chunks_per_file: How many chunks of one file a single clause may return.
        """
        if sort_params is None:
            sort_params = SortingParameters()

        search: Search[_EsFile] = self._document_type.search(using=self._elasticsearch)

        # `file_score` is part of this search's result whatever the caller sorts by,
        # and Elasticsearch computes no `_score` under a sort that does not name it --
        # which is every scan, since those sort on `sort_unique`.
        search = search.extra(track_scores=True)

        search = self._narrow_search_source(search, KNN_FILE_SOURCE_FILTER)

        filter_query = Q(
            "query_string",
            query=self._query_builder.build(query),
            default_operator="AND",
            # Be lenient because the index-level default fields are set dynamically
            # (index.query.default_field). Those fields can span multiple data types
            # (text, numeric, boolean, date), and query_string parsing would otherwise
            # fail when a term is incompatible with a field's type.
            lenient=True,
        )

        for i, q in enumerate(embedding_vectors):
            search = search.knn(  # pylint: disable=no-member
                field="embeddings.vector",
                k=files_k,
                num_candidates=files_k * KNN_CANDIDATES_FACTOR,
                query_vector=list(q),
                filter=filter_query,
                inner_hits={
                    # `_knn_embeddings_from_hit` reads the nested text and score only,
                    # and the text arrives through `fields` beside this.
                    "_source": {"excludes": ["embeddings.vector"]},
                    "fields": ["embeddings.text"],
                    "size": chunks_per_file,
                    "name": f"query_{i}",
                },
            )

        def page_handler(response: Response[_EsFile]):
            for hit in response.hits:
                yield from self._knn_embeddings_from_hit(hit)

        yield from self._paginate_search(
            search=search,
            query=query,
            sort_params=sort_params,
            pagination_params=pagination_params,
            per_page_callback=page_handler,
        )

    def get_full_paths_by_query(
        self,
        query: QueryParameters,
        tree_node_directory_path: str,
        page: TreePageRequest | None = None,
    ) -> TreePathsResult:
        """Return the direct children of ``tree_node_directory_path`` for tree browsing.

        Uses a single ``terms`` aggregation with an ``include`` regex so ES filters
        bucket keys natively at segment level.  The regex matches paths that are exactly
        one component deeper than ``tree_node_directory_path``, which are the direct
        children.

        Cursor pagination works by pruning documents that can only contribute to
        buckets already handed out, and dropping whatever the pruning over-admits
        after the aggregation — see ``_tree_cursor_filter`` for the filter each
        direction needs, and ``_page_directory_buckets`` for the drop.

        Args:
            page: Where the page resumes, how large it is and which way it is
                ordered.  Defaults to the first page of a full-size ascending
                listing.
        """
        page = page if page is not None else TreePageRequest()
        after = page.after
        # Match direct children only. An `include` is a Lucene RegExp, whose
        # metacharacters are not Python's, so the path is escaped for that grammar
        # and the `/[^/]+` suffix is the only part that stays syntax.
        include_regex = escape_lucene_regexp(tree_node_directory_path) + "/[^/]+"

        # Clamped exactly as get_flat_files_by_query clamps it, so one browse page
        # size cannot mean two different things. The ceiling is what the aggregation
        # can carry: every bucket brings a top_hits and two filter sub-aggregations.
        page_size = min(max(page.page_size, 1), TREE_PATH_MAX_ELEMENT_COUNT)
        # +1 to detect whether more pages exist. When `after` is set the cursor
        # filter re-admits buckets on the handed-out side of the cursor, which are
        # then dropped post-aggregation. An extra +1 covers the common case of a
        # single such bucket, so the "is there a next page?" check still sees N+1
        # results.
        requested_bucket_count = page_size + 1 + (1 if after is not None else 0)
        search = self._get_search_by_query(query=query, with_highlight=False)
        # Scope the aggregation to documents at or below the requested path.
        # The path_hierarchy tokenizer emits one token per path prefix, so a
        # term filter on full_path.tree restricts results to documents whose path
        # starts with tree_node_directory_path.  Root ("/") is skipped because the
        # "/" token is present on every document and the filter would be a no-op.
        if tree_node_directory_path != "/":
            search = search.filter(
                "term", **{"full_path.tree": tree_node_directory_path}
            )
        if after is not None:
            search = search.filter(
                self._tree_cursor_filter(
                    after=after, sort_direction=page.sort_direction
                )
            )
        search.aggs.bucket(
            "directory",
            self._build_directory_aggregation(
                include_regex=include_regex,
                size=requested_bucket_count,
                sort_direction=page.sort_direction,
            ),
        )
        # Ordered the same way as the buckets it supplies counts for: a terms
        # aggregation returns the `size` first keys in its own order, so counts
        # looked up from a window computed the other way round resolve to 0 and
        # the folders they belong to render without an expand arrow.
        search.aggs.bucket(
            "direct_children_by_parent",
            A(
                "terms",
                field="parent_path",
                include=include_regex,
                size=requested_bucket_count,
                order={"_key": page.sort_direction},
            ),
        )
        # When querying the root, add global aggregations to compute the
        # virtual root node's totals directly in ES.  These run over all
        # documents that match the user's search query (no path filter is
        # applied at root level), giving exact counts without summing the
        # individual child buckets on the client.
        is_root = tree_node_directory_path == "/"
        if is_root and after is None:
            search.aggs.bucket("total_files", A("filter", filter=Q("match_all")))
            search.aggs.bucket(
                "total_unseen", A("filter", filter=Q("term", seen=False))
            )
            search.aggs.bucket(
                "total_flagged", A("filter", filter=Q("term", flagged=True))
            )
        search = search[0:0]  # do not fetch hits
        # Tree counts must always reflect the live index state, not the
        # query's point-in-time snapshot. Counts change when files are
        # flagged/seen outside of the PIT window, so we execute directly
        # against the index.
        result = search.using(self._elasticsearch).execute()

        direct_children_counts: dict[str, int] = {
            str(b.key): b.doc_count
            for b in result.aggregations.direct_children_by_parent.buckets
        }

        bucket_page = self._page_directory_buckets(
            raw_buckets=list(result.aggregations.directory.buckets),
            page=TreePageRequest(
                after=after,
                page_size=page_size,
                sort_direction=page.sort_direction,
            ),
            requested_bucket_count=requested_bucket_count,
        )
        nodes = [
            self._build_tree_paths_node(
                key=str(b.key),
                doc_count=b.doc_count,
                first_hit_bucket=b.first_hit,
                unseen_bucket=b.unseen,
                flagged_bucket=b.flagged,
                direct_children_count=direct_children_counts.get(str(b.key), 0),
            )
            for b in bucket_page.buckets
        ]
        root_stats: TreePathsNode | None = None
        if is_root and after is None:
            root_stats = TreePathsNode(
                full_path=FilePurePath("/"),
                file_count=cast(int, result.aggregations.total_files.doc_count),
                unseen_count=cast(int, result.aggregations.total_unseen.doc_count),
                flagged_count=cast(int, result.aggregations.total_flagged.doc_count),
                direct_children_count=direct_children_counts.get(
                    tree_node_directory_path, 0
                ),
            )
        return TreePathsResult(
            nodes=nodes,
            next_page_cursor=bucket_page.next_cursor,
            root_stats=root_stats,
        )

    def get_tree_depth_limits(self, query: QueryParameters) -> TreeDepthLimits:
        """Report how deep the tree for this query goes, on both axes.

        Both are a plain `max` over an indexed field, so neither walks the
        documents it summarises.

        The answer describes documents indexed since those fields existed. A
        mapping change does not rewrite documents, so an index carrying older
        ones reports only what the newer ones reach - reindexing is what closes
        that gap, as it is for `recursion_depth`.
        """
        search = self._get_search_by_query(query=query, with_highlight=False)
        search = search[0:0]  # do not fetch hits
        search.aggs.metric("max_path_depth", "max", field="path_depth")
        search.aggs.metric("max_extraction_depth", "max", field="recursion_depth")
        # Against the live index, as the tree's own counts are: a depth limit
        # describes the tree the user is looking at now.
        result = search.using(self._elasticsearch).execute()

        path_depth = self.get_aggr(result, ["max_path_depth", "value"], default=None)
        extraction = self.get_aggr(
            result, ["max_extraction_depth", "value"], default=None
        )
        return TreeDepthLimits(
            # No matching document carries the field - an empty result set, or
            # an index predating it - and a tree with no nodes is zero deep.
            max_path_depth=int(path_depth) if path_depth else 0,
            max_extraction_depth=int(extraction) if extraction else 0,
        )

    @staticmethod
    def _tree_cursor_filter(after: str, sort_direction: SortDirection) -> Query:
        """Prune the documents that cannot contribute to a bucket past the cursor.

        Over-admitting is safe — ``_page_directory_buckets`` drops whatever comes
        back on the handed-out side of the cursor — but under-admitting loses a
        child, or returns it with a count that misses the documents the filter cut
        away.  The two directions need different filters to stay on that side.

        Ascending is a ``range`` on ``full_path.tree``.  The field is multi-value,
        so the filter admits a document when *any* of its path tokens exceeds the
        cursor, while the bucket that document contributes to can sort before it: a
        document ``//f/report/inner.pdf`` passes a cursor of ``//f/report.txt`` and
        re-creates the already emitted bucket ``//f/report``.

        Descending cannot mirror that.  Every document carries the shallow prefix
        tokens, which sort below any cursor, so an ``lt`` on ``full_path.tree``
        admits everything and the aggregation window never moves.  Pruning on the
        single-valued ``full_path.keyword`` instead is almost exact, and
        under-admits in one case: a sibling whose name is a string prefix of the
        cursor's name sorts below the cursor and must still be emitted, yet its
        documents sort above it — ``//dir/b/x`` is above a cursor of ``//dir/b-2``
        because ``/`` is 0x2F and ``-`` is 0x2D.  Those siblings are exactly the
        string prefixes of the cursor's last segment, so naming them restores the
        over-admit-then-drop shape.

        One ``term`` per character would make the clause count a property of the
        cursor, which is a caller-supplied string, so only the first
        ``TREE_CURSOR_PREFIX_CLAUSE_MAX`` are named.  Every sibling past that
        begins with the longest named prefix plus one character, so a single
        ``prefix`` clause covers all of them at once — wider than the terms it
        replaces, which only means more buckets for the post-aggregation drop to
        discard.
        """
        if sort_direction == "asc":
            return Q("range", **{"full_path.tree": {"gt": after}})
        parent, _, segment = after.rpartition(PATH_SEPARATOR)
        named = min(len(segment), TREE_CURSOR_PREFIX_CLAUSE_MAX)
        prefix_siblings = [
            Q(
                "term",
                **{"full_path.tree": f"{parent}{PATH_SEPARATOR}{segment[:length]}"},
            )
            for length in range(1, named + 1)
        ]
        if named < len(segment):
            prefix_siblings.append(
                Q(
                    "prefix",
                    **{
                        "full_path.tree": (
                            f"{parent}{PATH_SEPARATOR}{segment[: named + 1]}"
                        )
                    },
                )
            )
        return Q(
            "bool",
            should=[
                Q("range", **{"full_path.keyword": {"lt": after}}),
                *prefix_siblings,
            ],
            minimum_should_match=1,
        )

    @staticmethod
    def _build_directory_aggregation(
        include_regex: str, size: int, sort_direction: SortDirection
    ) -> Agg[_EsFile]:
        """Build the terms aggregation over the direct children of a directory.

        One bucket per child path, each carrying the top hit and the seen/flagged counts
        needed to turn it into a TreePathsNode.
        """
        dir_aggregation: Agg[_EsFile] = A(
            "terms",
            field="full_path.tree",
            include=include_regex,
            size=size,
            # By bucket key, which is what the cursor resumes from: any other order
            # would leave the cursor naming a position the next window cannot find.
            order={"_key": sort_direction},
        )
        dir_aggregation.bucket(
            "first_hit",
            # Ascending whichever way the page is ordered: a bucket key is a prefix
            # of every path under it, so the lowest of them is the bucket's own
            # document when the bucket is a file, which is how a leaf is told from a
            # directory.
            A(
                "top_hits",
                size=1,
                sort=[{"full_path.keyword": "asc"}],
                _source=["full_path", "seen", "flagged", *MIME_SOURCE_FIELDS],
            ),
        )
        dir_aggregation.bucket(
            "unseen",
            A("filter", filter=Q("term", seen=False)),
        )
        dir_aggregation.bucket(
            "flagged",
            A("filter", filter=Q("term", flagged=True)),
        )
        return dir_aggregation

    @staticmethod
    def _page_directory_buckets(
        raw_buckets: list[Any],
        page: TreePageRequest,
        requested_bucket_count: int,
    ) -> _DirectoryBucketPage:
        """Cut one page out of the direct-children buckets ES returned.

        Every bucket on the handed-out side of the cursor is dropped, not just the
        cursor bucket itself: the cursor filter over-admits in both directions, and
        anything it re-admits was already emitted on an earlier page.  Which side
        that is follows the sort direction.
        """
        after = page.after
        descending = page.sort_direction == "desc"

        def is_fresh(bucket: Any) -> bool:
            if after is None:
                return True
            return str(bucket.key) < after if descending else str(bucket.key) > after

        fresh_buckets = [b for b in raw_buckets if is_fresh(b)]
        page_buckets = fresh_buckets[: page.page_size]
        # ES filled the requested window, so further buckets exist even when dropping
        # re-admitted ones shortened this page below the page size.
        has_more = (
            len(fresh_buckets) > page.page_size
            or len(raw_buckets) >= requested_bucket_count
        )
        if not has_more or not page_buckets:
            # A cursor is only ever the key of a bucket just handed out, so it always
            # advances on the one it replaces.  With nothing handed out there is no
            # such key: every bucket ES returned was already seen, and resuming from
            # the furthest of them would ask for the same window again, forever.
            return _DirectoryBucketPage(buckets=page_buckets, next_cursor=None)
        # The last bucket handed out, so the next page resumes right after it.
        return _DirectoryBucketPage(
            buckets=page_buckets, next_cursor=str(page_buckets[-1].key)
        )

    def get_flat_files_by_query(
        self,
        query: QueryParameters,
        filename: str | None = None,
        page: FlatPageRequest | None = None,
    ) -> FlatFilesResult:
        """Return a paginated flat list of all leaf files matching the query.

        Used by the AI search_by_filename tool to search files by name across the whole index.

        If ``filename`` is provided, a case-insensitive wildcard query is applied on
        ``full_path.keyword`` (must match) with an additional boost on
        ``short_name.keyword`` (should match) so that hits where the filename itself
        matches rank above hits where only a parent folder matches.

        Hits are sorted by ``[_score desc, full_path.keyword asc]``, so the boost above
        decides the order and the path only breaks ties — which it has to, because
        ``search_after`` can only resume a total order.

        Re-indexing a changed file under the same path leaves two live documents, and
        they are deduplicated here rather than by collapsing: Elasticsearch accepts
        ``collapse`` alongside ``search_after`` only when the sort is the collapse field
        and nothing else, which rules it out as soon as ``_score`` leads the sort.  Two
        documents for one path score identically for this query in every ordinary case,
        so they arrive next to each other; the path the cursor carries closes the one
        gap that leaves, a pair split across a page boundary.

        Cursor pagination uses ``search_after`` over that same sort: the cursor is the
        sort tuple of the last hit of the previous page rather than a value that has
        to be interpreted.  A page can therefore hold fewer than ``page_size`` nodes
        without meaning the result set is exhausted — ``next_cursor`` decides that.

        Resumability depends on the sort keys staying put, which only a snapshot
        guarantees.  A query carrying a point-in-time is therefore paged against that
        snapshot, and the cursor carries the id so every page reads the same one.
        Without a point-in-time the pages read the live index, where ``_score`` — the
        primary sort key — drifts as documents are indexed, deleted and merged, so
        the ordering is only resumable while the index is unchanged.

        Args:
            page: Where the page resumes and how large it is.  Defaults to the
                first page of a full-size listing.

        Raises:
            InvalidPaginationCursorError: ``page.after`` was not produced by this
                search, or belongs to a different query.
        """
        page = page if page is not None else FlatPageRequest()
        # At least one hit, because the lookahead hit that answers "is there a next
        # page?" is the hit beyond the page, which an empty page has no cursor to
        # resume from. The ceiling is the shared browse page size rather than
        # anything this search needs — it fetches hits and runs no aggregation — so
        # that one setting cannot mean two sizes across the two browse tools.
        page_size = min(max(page.page_size, 1), TREE_PATH_MAX_ELEMENT_COUNT)
        # Binds the cursor to the result set it was minted for.  Both inputs
        # matter: the REST caller varies search_string, the AI tool varies
        # filename, and either changes which hits the sort positions refer to.
        digest = SearchAfterCursor.digest(query.search_string, filename or "")
        cursor = page.after
        if cursor is not None:
            cursor.validate_for(expected_src="flat_files", expected_digest=digest)
        if cursor is not None and cursor.pit is not None:
            # Keep paging on the snapshot the previous page read instead of a
            # fresh one, so the sort positions the cursor refers to still hold.
            query = query.model_copy(update={"query_id": cursor.pit})
        search = self._get_search_by_query(query=query, with_highlight=False)
        if filename:
            search = search.query(
                "bool",
                must=[
                    Q(
                        "wildcard",
                        **{
                            "full_path.keyword": {
                                "value": f"*{filename}*",
                                "case_insensitive": True,
                            }
                        },
                    )
                ],
                should=[
                    Q(
                        "wildcard",
                        **{
                            "short_name.keyword": {
                                "value": f"*{filename}*",
                                "case_insensitive": True,
                                "boost": 3.0,
                            }
                        },
                    )
                ],
            )
        search = search.source(
            includes=[
                "full_path",
                "seen",
                "flagged",
                "recursion_depth",
                *MIME_SOURCE_FIELDS,
            ]
        )
        # Relevance leads: the should-clause above exists to rank a hit whose own name
        # matches over one where only a parent folder does, which means nothing unless
        # _score is a sort key. The path breaks ties into a total order for
        # search_after.
        search = search.sort(
            {"_score": {"order": "desc"}},
            {"full_path.keyword": {"order": "asc"}},
        )
        if cursor is not None:
            search = search.extra(search_after=cursor.last_sort)
        # +1 to detect whether more pages exist
        search = search.extra(size=page_size + 1)
        result = self._execute_search_with_query(search=search, query=query)

        hits = list(result.hits)
        page_hits = hits[:page_size]
        nodes = self._distinct_flat_file_nodes(page_hits, cursor)
        next_cursor = (
            SearchAfterCursor(
                src="flat_files",
                last_sort=list(page_hits[-1].meta.sort),
                # The snapshot this page was read against, so the next one reads the
                # same. None when the caller paged without one, which leaves the sort
                # keys free to drift between pages.
                pit=query.query_id,
                query_digest=digest,
            )
            if len(hits) > len(page_hits)
            else None
        )
        return FlatFilesResult(
            nodes=nodes,
            next_cursor=next_cursor,
            # Left at the ES default of 10k rather than tracked exactly: this count
            # exists to tell the caller roughly how much is left, and count_relation
            # reports "gte" once the cap is hit, which is honest. Counting every hit
            # of a wildcard search on every page is not worth that.
            total_count=result.hits.total.value,  # type: ignore[attr-defined]
            count_relation=result.hits.total.relation,  # type: ignore[attr-defined]
        )

    def get_spine_by_path(
        self,
        query: QueryParameters,
        full_path: str,
    ) -> TreePathsResult:
        """Return one TreePathsNode per path segment from the first non-root ancestor
        down to full_path (inclusive), in root-to-leaf order, plus root aggregations.

        Uses a single terms aggregation with an include filter so only the exact
        ancestor paths are returned — no pagination needed.  Global filter aggregations
        are added to compute the virtual root node's totals in the same ES request, so
        the caller never has to sum children client-side.
        """
        target = PurePosixPath(full_path)
        spine_paths = [
            str(p) for p in reversed(list(target.parents)) if str(p) not in ("/", "//")
        ] + [full_path]

        if not spine_paths:
            return TreePathsResult(nodes=[], root_stats=None)

        terms_agg: Agg[_EsFile] = A(
            "terms",
            field="full_path.tree",
            include=spine_paths,
            size=len(spine_paths),
        )
        terms_agg.bucket(
            "first_hit",
            A(
                "top_hits",
                size=1,
                sort=[{"full_path.keyword": "asc"}],
                _source=["full_path", "seen", "flagged", *MIME_SOURCE_FIELDS],
            ),
        )
        terms_agg.bucket("unseen", A("filter", filter=Q("term", seen=False)))
        terms_agg.bucket("flagged", A("filter", filter=Q("term", flagged=True)))

        parent_path_spine_agg: Agg[_EsFile] = A(
            "terms",
            field="parent_path",
            include=spine_paths,
            size=len(spine_paths),
        )

        search = self._get_search_by_query(query=query, with_highlight=False)
        search.aggs.bucket("spine", terms_agg)
        search.aggs.bucket("direct_children_by_parent", parent_path_spine_agg)
        search.aggs.bucket("total_files", A("filter", filter=Q("match_all")))
        search.aggs.bucket("total_unseen", A("filter", filter=Q("term", seen=False)))
        search.aggs.bucket("total_flagged", A("filter", filter=Q("term", flagged=True)))
        search = search[0:0]
        result = search.using(self._elasticsearch).execute()

        direct_children_counts: dict[str, int] = {
            str(b.key): b.doc_count
            for b in result.aggregations.direct_children_by_parent.buckets
        }

        nodes = [
            self._build_tree_paths_node(
                key=str(bucket.key),
                doc_count=bucket.doc_count,
                first_hit_bucket=bucket.first_hit,
                unseen_bucket=bucket.unseen,
                flagged_bucket=bucket.flagged,
                direct_children_count=direct_children_counts.get(str(bucket.key), 0),
            )
            for bucket in result.aggregations.spine.buckets
        ]
        nodes.sort(key=lambda n: str(n.full_path).count("/"))
        if not any(str(n.full_path) == full_path for n in nodes):
            return TreePathsResult(nodes=[], root_stats=None)
        root_stats = TreePathsNode(
            full_path=FilePurePath("/"),
            file_count=cast(int, result.aggregations.total_files.doc_count),
            unseen_count=cast(int, result.aggregations.total_unseen.doc_count),
            flagged_count=cast(int, result.aggregations.total_flagged.doc_count),
        )
        return TreePathsResult(nodes=nodes, root_stats=root_stats)

    @staticmethod
    def _build_tree_paths_node(
        key: str,
        doc_count: int,
        first_hit_bucket: Any,
        unseen_bucket: Any,
        flagged_bucket: Any,
        direct_children_count: int = 0,
    ) -> TreePathsNode:
        """Build a TreePathsNode from pre-extracted aggregation bucket fields."""
        dirpath = FilePurePath(key)
        file_id = None
        is_unseen = False
        is_flagged = False
        # The top hit is the alphabetically first document *under* the bucket, which is
        # the node itself only for a leaf. A directory's hit describes some descendant,
        # so its type says nothing about the directory and stays unset.
        mime = MimeFields(mime_type=None, mime_type_group=None)
        hits = first_hit_bucket.hits.hits
        if hits and str(hits[0]["_source"]["full_path"]) == key:
            file_id = hits[0]["_id"]
            try:
                is_unseen = not hits[0]["_source"]["seen"]
            except KeyError:
                pass
            try:
                is_flagged = bool(hits[0]["_source"]["flagged"])
            except KeyError:
                pass
            source = hits[0]["_source"]
            mime = resolve_mime_fields(lambda field: read_source_field(source, field))
        return TreePathsNode(
            full_path=dirpath,
            file_count=cast(int, doc_count) - (1 if file_id is not None else 0),
            file_id=file_id,
            unseen_count=cast(int, unseen_bucket.doc_count) - (1 if is_unseen else 0),
            is_unseen=is_unseen,
            flagged_count=cast(int, flagged_bucket.doc_count)
            - (1 if is_flagged else 0),
            is_flagged=is_flagged,
            direct_children_count=direct_children_count,
            mime_type=mime.mime_type,
            mime_type_group=mime.mime_type_group,
        )

    @staticmethod
    def _build_flat_file_node(hit: _EsFile) -> TreePathsNode:
        """Build a TreePathsNode for a single leaf file hit.

        The descendant counts are always zero: a leaf file has no children, and
        its own seen/flagged state is reported through is_unseen / is_flagged.
        Missing flags default to seen and unflagged, as in _build_tree_paths_node.
        """
        mime = resolve_mime_fields(lambda field: getattr(hit, field, None))
        return TreePathsNode(
            full_path=FilePurePath(str(hit.full_path)),
            file_count=0,
            file_id=hit.meta.id,
            unseen_count=0,
            is_unseen=not bool(getattr(hit, "seen", True)),
            flagged_count=0,
            is_flagged=bool(getattr(hit, "flagged", False)),
            mime_type=mime.mime_type,
            mime_type_group=mime.mime_type_group,
            recursion_depth=int(getattr(hit, "recursion_depth", 0) or 0),
        )

    @classmethod
    def _distinct_flat_file_nodes(
        cls, page: list[_EsFile], cursor: SearchAfterCursor | None
    ) -> list[TreePathsNode]:
        """Build the nodes of one flat-file page, one per path.

        See get_flat_files_by_query for why the duplicates are dropped here instead of
        by collapsing, and why the cursor's own path has to be dropped with them.
        """
        previous_path = (
            str(cursor.last_sort[_FLAT_FILES_PATH_SORT_POSITION])
            if cursor is not None
            and len(cursor.last_sort) > _FLAT_FILES_PATH_SORT_POSITION
            else None
        )
        seen_paths = {previous_path}
        nodes: list[TreePathsNode] = []
        for hit in page:
            node = cls._build_flat_file_node(hit)
            if str(node.full_path) in seen_paths:
                continue
            seen_paths.add(str(node.full_path))
            nodes.append(node)
        return nodes

    @staticmethod
    def _parse_tree_bucket(path: Any) -> TreePathsNode:
        """Build a TreePathsNode from a single composite aggregation bucket."""
        return FileRepository._build_tree_paths_node(
            key=str(path.key.path),
            doc_count=path.doc_count,
            first_hit_bucket=path.first_hit,
            unseen_bucket=path.unseen,
            flagged_bucket=path.flagged,
            direct_children_count=0,
        )
