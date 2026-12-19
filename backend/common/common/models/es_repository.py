# pylint: disable=too-many-lines
import logging
import time
from abc import abstractmethod
from contextlib import contextmanager
from typing import (
    Any,
    Callable,
    Generator,
    Generic,
    Iterator,
    Literal,
    NamedTuple,
    Sequence,
    TypeVar,
)
from uuid import UUID, uuid4

from elastic_transport import ObjectApiResponse
from elasticsearch import ApiError, Elasticsearch, NotFoundError, TransportError
from elasticsearch.dsl import Boolean, Document, Index, Keyword, Q, Search
from elasticsearch.dsl.connections import get_connection
from elasticsearch.dsl.document_base import DocumentBase
from elasticsearch.dsl.response import Response
from elasticsearch.helpers import streaming_bulk
from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator
from pydantic.main import IncEx

from common.messages.messages import (
    MessageFileUpdate,
    PubSubMessage,
)
from common.messages.pubsub_service import PubSubService
from common.models.base_repository import (
    BaseRepository,
    BulkOperationResult,
    RepositoryBulkSaveError,
    RepositoryObject,
)
from common.services.lazybytes_service import FileStorageLazyBytes
from common.services.query_builder import (
    DEFAULT_PIT_KEEPALIVE,
    SEARCH_FIELD_ALIASES,
    KeepAlive,
    QueryBuilder,
    QueryParameters,
    SearchFieldAlias,
)
from common.settings import MAX_PAGE_SIZE
from common.utils.pydantic_field_paths import iter_field_paths_by_type
from common.utils.unique_list import unique_list

logger = logging.getLogger(__name__)

# This is here and set to a very large value because
# I didn't find a way to disable the timeout. None and False
# does not work...
INDEX_OPERATION_TIMEOUT = "9999d"
INDEX_CLOSE_TIMEOUT_S = 60
INDEX_CLOSE_POLL_INTERVAL_S = 0.5
# How long an index may take to allocate its shards. Cloning an index recovers every
# segment of it, so this scales with the size of the data rather than with the size of
# the cluster.
INDEX_GREEN_TIMEOUT_S = 5 * 60 * 60
INDEX_GREEN_POLL_INTERVAL_S = 2.0
DEFAULT_PAGE_SIZE = 10
_ID_SCAN_PAGE_SIZE = 5000

# Relevance, which is scored per query rather than held by any field of the index.
SCORE_SORT_FIELD = "_score"

# Substituted for documents that have no value for a date sort field, per sort
# direction, so that they keep sorting last.
#
# Left to itself Elasticsearch sorts them with Long.MIN_VALUE descending and
# Long.MAX_VALUE ascending, and its date parser rejects Long.MIN_VALUE as out of
# range.  Those numbers are handed to the client as the page's cursor, so the
# search_after that resumes from such a document answers 400 and paging stops at
# the first document without a date.  An explicit bound inside the range the
# parser accepts survives that round trip.
_DATE_SORT_MISSING_BOUNDS: dict[str, int] = {
    # 0001-01-01T00:00:00Z
    "desc": -62135596800000,
    # 9999-12-31T23:59:59.999Z
    "asc": 253402300799999,
}


class InvalidSortFieldExceptions(Exception):
    pass


class _FieldMapping(NamedTuple):
    """How an index maps one field.

    Attributes:
        mapping_type: The field's own mapping type.
        keyword_sub_field_type: Mapping type of its ``keyword`` sub-field, or None
            where it has none.
    """

    mapping_type: str
    keyword_sub_field_type: str | None


class _FieldMappings:
    """What an index maps a set of fields as, as ``get_field_mapping`` answers it.

    Every descent into the response happens here, so a shape the index did not
    answer with is reported as a sort field the caller cannot have rather than as a
    ``KeyError`` from the middle of resolving one.
    """

    def __init__(self, index_name: str, fields: list[str], response: Any) -> None:
        try:
            self._mappings = response[index_name]["mappings"]
        except (KeyError, TypeError) as ex:
            raise InvalidSortFieldExceptions(
                f"Index {index_name} returned no field mappings for {fields}"
            ) from ex

    def mapping_of(self, field: str) -> _FieldMapping:
        """How ``field`` is mapped.

        Raises:
            InvalidSortFieldExceptions: when the index maps no such field.
        """
        # The response keys a field by its full path and its mapping by the leaf
        # name alone, a multi-field's sub-field included.
        leaf = field.split(".")[-1]
        try:
            mapping = self._mappings[field]["mapping"][leaf]
            mapping_type = mapping["type"]
            keyword_sub_field = mapping.get("fields", {}).get("keyword")
        except (AttributeError, KeyError, TypeError) as ex:
            raise InvalidSortFieldExceptions(f"Invalid sort field: {field}") from ex
        return _FieldMapping(
            mapping_type=mapping_type,
            keyword_sub_field_type=(
                None if keyword_sub_field is None else keyword_sub_field.get("type", "")
            ),
        )


class PointInTimeExpiredError(Exception):
    """Raised when a query's point-in-time no longer exists in Elasticsearch.

    Transient by nature: the snapshot lapsed because its keep_alive ran out, and the
    same work succeeds against a fresh one.  It is an error rather than something
    papered over because a search cannot be resumed across snapshots — ``search_after``
    holds literal sort values, and both ``_score`` and the ``_shard_doc`` tiebreaker ES
    appends under a point-in-time mean something different in the next one.  Reopening
    silently and replaying the tuple hands back a page positioned against values that
    no longer exist, which reads as duplicated or skipped documents.
    """

    MESSAGE = (
        "The point-in-time for this query has expired. Open a new one and start "
        "again from the first page."
    )

    # The message is an argument so that the exception survives the pickle
    # round-trip Celery does when re-raising it in the caller.
    def __init__(self, message: str = MESSAGE) -> None:
        super().__init__(message)


class SourceFilter(BaseModel):
    """Which ``_source`` fields one read fetches.

    A read that names a filter answers with a **partial** object: every field outside
    the filter holds its default on the model rather than the value the document
    carries.  Such an object is for reading only, and ``to_es_dict`` refuses it --
    ``save`` and ``bulk_save`` replace the whole document, so writing one back persists
    those defaults over values the read never looked at, silently and for every omitted
    field at once.  ``update`` writes only the fields its ``include`` names, and is
    refused all the same: ``to_es_dict`` cannot tell a field the read fetched from one
    the model defaulted, so it cannot tell which of the two an ``include`` has named.

    A filter narrows in one direction.  Naming the fields to fetch is the direction a
    caller that reads a fixed handful of them takes; naming the fields to leave out is
    for a caller that goes on to serialise whatever the document happens to carry,
    where a list of wanted fields cannot be kept complete.  Combining the two would
    leave a field's absence attributable to either.

    The fields the object cannot be validated without are added by the repository, so
    an ``includes`` filter names only what its caller goes on to read -- and a filter
    that names nothing at all fetches exactly those, which is the whole of what a
    caller asking whether a document exists needs.

    Instances are frozen.  A filter is stamped onto every object the read it was issued
    with produced, and the module-level ones are shared by every read through them, so a
    mutation would change what objects already handed out report they were read with.

    Attributes:
        includes: Dotted ``_source`` paths to fetch, beside the ones every read of the
            type fetches anyway.  Those are the required fields of the type itself: a
            path naming ``a.b`` fetches that leaf of ``a`` alone, so the caller that
            names it is responsible for every field ``a`` cannot be validated without.
        excludes: Dotted ``_source`` paths to leave out of an otherwise complete read.
            Wildcards are refused -- ``_source`` accepts them, and one that happened to
            match a required field would drop it past the check that a read cannot
            leave a required field out.
    """

    model_config = ConfigDict(frozen=True)

    includes: list[str] = Field(default_factory=list)
    excludes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _narrows_in_one_direction(self) -> "SourceFilter":
        if self.includes and self.excludes:
            raise ValueError(
                "A source filter names the fields to fetch or the fields to leave"
                " out, not both."
            )
        return self

    @model_validator(mode="after")
    def _leaves_out_named_fields_only(self) -> "SourceFilter":
        wildcards = [path for path in self.excludes if "*" in path]
        if wildcards:
            raise ValueError(
                f"A source filter cannot leave out a wildcard path: {', '.join(wildcards)}."
                " What such a path matches is decided inside Elasticsearch, so a"
                " required field among them would be dropped unnoticed."
            )
        return self


class PartialObjectWriteError(Exception):
    """Raised when an object produced by a narrowed read is serialised for a write.

    An object whose ``_source`` was filtered carries a default wherever the read did not
    look, and ``save`` and ``bulk_save`` replace the whole document, so a write persists
    those defaults over the stored values.  ``update`` writes a named subset of the
    fields and is refused too, because the object no longer says which of its values
    came from the document.  A caller that writes has to read the object complete.
    """


class _EsMeta(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    index: str | None = None
    highlight: dict[str, list[str]] | None = None
    score: float | None = None
    version: int | None = None
    seq_no: int | None = None
    primary_term: int | None = None


_SCORE_SAMPLE_SIZE = 10


class QueryScoreStats(NamedTuple):
    total: int
    max_score: float | None
    avg_score: float | None


class EsRepositoryObject(RepositoryObject):
    @model_validator(mode="before")
    @classmethod
    def _load_id(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        es_meta = data.get("es_meta", {})
        es_meta_id = es_meta.get("id") if isinstance(es_meta, dict) else None
        if es_meta_id is None:
            # Loading from serialised JSON (e.g. MANIFEST): promote id_ or id → es_meta.id
            id_val = data.get("id_") or data.get("id")
            if id_val is not None:
                if isinstance(es_meta, dict):
                    data["es_meta"] = {"id": id_val, **es_meta}
                else:
                    data["es_meta"] = {"id": id_val}
        return data

    @computed_field  # type: ignore[misc]
    @property
    def id_(self) -> UUID:
        return self.es_meta.id  # pylint: disable=no-member

    @id_.setter
    def id_(self, id_: UUID):
        self.es_meta.id = id_  # pylint: disable=assigning-non-slot

    @computed_field  # type: ignore[misc]
    @property
    def deduplication_fingerprint(self) -> str:
        return str(self.id_)

    es_meta: _EsMeta = Field(default_factory=_EsMeta, exclude=True)
    # The sort_unique field is required for sorted pagination requests using `search_after`
    # When issue a sorted pagination request, we always implicitly add `sort_unique` to
    # the sort fields so that elasticsearch pagination correctly works for entries which
    # have an exact match on all other sort fields.
    sort_unique: UUID = Field(default_factory=uuid4)
    hidden: bool = False
    # What the read that produced this object fetched, None for a complete document.
    # Excluded from serialisation because it describes the read and not the document,
    # and because emitting it is precisely what `to_es_dict` refuses to do.
    #
    # Excluding it means it does not survive a serialisation round trip either: an
    # object dumped with `model_dump`/`model_dump_json` and validated back comes out
    # looking complete. A caller of `model_validate_json` therefore learns nothing about
    # whether the fields are all there, and one that writes the result has to know where
    # the JSON came from. Celery keeps it, but only because `task_serializer` is
    # "pickle", which carries `__dict__` rather than a dump.
    source_filter: SourceFilter | None = Field(default=None, exclude=True)

    @classmethod
    def required_source_fields(cls) -> list[str]:
        """Field names a narrowed read of this type cannot leave out.

        A ``_source`` filter that drops one of these answers with a document that does
        not validate at all, so every narrowed read fetches them whether or not its
        caller named them.

        These are pydantic field names, and so are the ``_source`` keys they have to
        match: ``to_es_dict`` dumps without ``by_alias``, and the one key it renames is
        ``id_`` to ``id``, which is computed rather than required.  A required field
        declaring an alias would break that correspondence, and this is where the two
        would have to be reconciled.
        """
        return [name for name, field in cls.model_fields.items() if field.is_required()]

    def to_es_dict(
        self, include: IncEx | None = None, exclude: IncEx | None = None
    ) -> dict:
        if self.source_filter is not None:
            raise PartialObjectWriteError(
                f"{type(self).__name__} was read with a source filter"
                f" ({self.source_filter.model_dump_json()}) and carries a default for"
                " every field outside it. Read it complete before writing it."
            )
        es_dict = self.model_dump(mode="json", include=include, exclude=exclude)
        # Expose id_ as 'id' in the ES body so it is searchable as id:<uuid>
        if "id_" in es_dict:
            es_dict["id"] = es_dict.pop("id_")
        return es_dict


class EsIdObject(RepositoryObject):
    @property
    def id_(self) -> UUID:
        return self.es_meta.id  # pylint: disable=no-member

    @id_.setter
    def id_(self, id_: UUID):
        self.es_meta.id = id_  # pylint: disable=assigning-non-slot

    es_meta: _EsMeta = Field(default_factory=_EsMeta, exclude=True)
    sort_value: str
    sort: list[Any]


class _EsRepositoryDocument(Document):
    id = Keyword()
    deduplication_fingerprint = Keyword()
    sort_unique = (
        Keyword()
    )  # see comment in EsRepositoryObject why this field is needed
    hidden = Boolean()

    def to_es_dict(self) -> dict:
        document_dict = self.to_dict()

        # populate es_meta
        es_meta_dict = {**document_dict.get("es_meta", {}), **self.meta.to_dict()}
        if len(es_meta_dict) > 0:
            document_dict["es_meta"] = es_meta_dict

        return document_dict

    @classmethod
    def get_default_fields(cls) -> list[str]:
        """Extract all field names from the document mapping, including nested fields
        and multi-fields.

        Returns a list of field names that can be used for index.query.default_field
        setting to limit default search scope and improve performance.
        """

        def extract_fields(mapping: dict, prefix: str = "") -> list[str]:
            """Recursively extract field names from mapping dictionary.

            Args:
                mapping: The mapping dictionary (can contain 'properties' or 'fields')
                prefix: The current field path prefix (for nested fields)

            Returns:
                List of field names including nested paths
                (e.g., 'parent.child', 'title.keyword')
            """
            fields = []
            for field_name, field_config in mapping.items():
                # Build the full field path
                full_path = f"{prefix}.{field_name}" if prefix else field_name
                fields.append(full_path)

                if isinstance(field_config, dict):
                    # Recurse into nested object properties
                    if "properties" in field_config:
                        nested_fields = extract_fields(
                            field_config["properties"], full_path
                        )
                        fields.extend(nested_fields)

                    # Recurse into multi-fields
                    if "fields" in field_config:
                        multi_fields = extract_fields(field_config["fields"], full_path)
                        fields.extend(multi_fields)

            return fields

        mapping_dict = cls._doc_type.mapping.to_dict()
        field_names = extract_fields(mapping_dict.get("properties", {}))
        for field_name in list(field_names):
            if is_excluded_from_default_fields(field_name, cls):
                field_names.remove(field_name)
        return field_names


EsRepositoryObjectT = TypeVar("EsRepositoryObjectT", bound=EsRepositoryObject)
EsRepositoryDocumentT = TypeVar("EsRepositoryDocumentT", bound=_EsRepositoryDocument)


class QuerySearchResult(BaseModel, Generic[EsRepositoryObjectT]):
    """Result of searching files in the database."""

    objs: list[EsRepositoryObjectT]
    total: int


class PagedSearchResult(BaseModel, Generic[EsRepositoryObjectT]):
    """A single page of search results with the true ES total.

    Attributes:
        objs: The objects on this page.
        total_hits: Total number of documents matching the query, across all
            pages.  Named differently from ``QuerySearchResult.total``, which
            is a per-page count.
        count_relation: For ``eq`` the count is exact, while ``gte`` marks
            that there are more than 10k hits.
        has_more: Whether a further page exists.  Determined by fetching one
            document beyond the page, so it stays correct when the result set
            size is an exact multiple of the page size.  This is the
            authoritative termination signal for callers.
        next_sort_id: Sort values of the last hit on this page, to be passed as
            ``PaginationParameters.sort_id`` to fetch the next page.  ``None``
            when the page is empty.
    """

    objs: list[EsRepositoryObjectT]
    total_hits: int
    count_relation: str | None = None
    has_more: bool = False
    next_sort_id: list[Any] | None = None

    @model_validator(mode="after")
    def _more_pages_require_a_cursor(self) -> "PagedSearchResult[EsRepositoryObjectT]":
        """Reject the one combination no caller can act on.

        A caller told that a further page exists has to be given the sort values to
        fetch it with, so the two fields are only ever consistent together.
        """
        if self.has_more and self.next_sort_id is None:
            raise ValueError(
                "has_more is True without a next_sort_id: the caller would be told "
                "to page on with no cursor to page with."
            )
        return self


#: Which way a sort runs. One spelling for the whole package: it reaches the
#: OpenAPI schema, so a second one becomes a second enum in the generated client.
SortDirection = Literal["asc", "desc"]


class SortingParameters(BaseModel):
    # The description published here is the list the sort accepts: the alias table
    # names the fields each of its names orders by, and a name with none of them is a
    # query term that `_get_sort_by_field` rejects.
    sort_by_field: str = Field(
        default=SCORE_SORT_FIELD,
        description=(
            f"Field to order by: '{SCORE_SORT_FIELD}' for relevance, a mapped field"
            " by its full name (e.g. 'uploaded_datetime'), or one of the names a"
            " search string accepts in place of several fields — "
            + ", ".join(
                f"'{alias}'"
                for alias, alias_fields in SEARCH_FIELD_ALIASES.items()
                if alias_fields.is_sortable
            )
            + ". Such a name orders by the first of the fields it stands for that the"
            " index can order by."
        ),
    )
    sort_direction: SortDirection = "asc"


class _MappedSortField(NamedTuple):
    """One index field a sort can read.

    Attributes:
        name: Field to sort on. For a text field this is its keyword sub-field,
            which is the only part of it that can be sorted on.
        source_path: Where the same value sits in ``_source``, which is the text
            field itself rather than its keyword sub-field.
        mapping_type: Mapping type of ``name``.
    """

    name: str
    source_path: str
    mapping_type: str


class SortField(NamedTuple):
    """A sort field resolved against the index mapping.

    Attributes:
        name: Field to name in the sort clause.
        mapping_type: Mapping type of the values sorted on, or None for ``_score``,
            which is scored per query rather than mapped.
        source_path: Where the sorted value sits in ``_source``, so that the value
            reported beside a hit is the one its position was decided by.
            ``_score`` is not in ``_source`` and names itself, which filters every
            field out of an id scan's source.
        sort_direction: Direction to order by. It also decides which value of a
            multi-valued field the order turns on, and so which one is reported.
    """

    name: str
    mapping_type: str | None
    source_path: str
    sort_direction: SortDirection

    @property
    def is_score(self) -> bool:
        """Whether the order is relevance, which no field of the index holds."""
        return self.mapping_type is None

    @classmethod
    def from_mapped(
        cls, mapped: _MappedSortField, sort_direction: SortDirection
    ) -> "SortField":
        """A sort over one field of the mapping."""
        return cls(
            name=mapped.name,
            mapping_type=mapped.mapping_type,
            source_path=mapped.source_path,
            sort_direction=sort_direction,
        )


def _read_source_path(document_dict: Any, path: str) -> Any:
    """Follow a dotted ``_source`` path, or None where the document does not go."""
    current: Any = document_dict
    for part in path.split("."):
        try:
            current = current[part]
        except (KeyError, TypeError):
            # The document has no value at this path.  Dropping what the descent
            # reached so far matters: keeping it stringifies the half-walked
            # document into the value the client displays.
            return None
    return current


def _sort_value_of(document_dict: Any, sort_field: SortField) -> str:
    """The sorted value of one hit, resolved exactly as its position was.

    Reading a different field than the one that ordered the page puts a value on the
    card that disagrees with where the card is.
    """
    if sort_field.is_score:
        # _score is scored per query rather than stored, so it arrives as metadata.
        return str(document_dict["es_meta"]["score"])
    value = _read_source_path(document_dict, sort_field.source_path)
    if isinstance(value, (list, tuple)):
        # Elasticsearch orders a multi-valued field by its lowest value ascending
        # and its highest descending, so the value reported is that same extreme.
        if not value:
            return ""
        extreme = min if sort_field.sort_direction == "asc" else max
        return str(extreme(value))
    return "" if value is None else str(value)


class PaginationParameters(BaseModel):
    sort_id: list[Any] = Field(default_factory=list)
    page_size: int = DEFAULT_PAGE_SIZE


class LeadingSnippetHighlight(BaseModel):
    """Highlight that falls back to the start of a field when nothing matched.

    ES answers with the first ``max_chars`` characters of ``field`` for hits the
    query did not match inside it, which turns the highlighter into the source of
    the fallback snippet.  Callers that only need a capped snippet can therefore
    leave the field out of ``_source`` instead of shipping all of it and cutting
    it down afterwards.

    Attributes:
        field: Field to highlight.
        max_chars: Number of leading characters to return when nothing matched.
    """

    field: str
    max_chars: int


class ReinitOutcome(NamedTuple):
    """What a reinit left behind.

    Attributes:
        backup_index: Index holding the data as it stood before the reinit. It is the
            index itself when the reinit created it rather than rebuilding it.
        reindex_task: Elasticsearch task copying the data into the rebuilt index. It
            runs on after the reinit returns, and is None when there was nothing to
            copy.
    """

    backup_index: str
    reindex_task: str | None


#: Fetched by every narrowed read on top of what its filter names, so that a resolved
#: include list is never empty -- which Elasticsearch would read as no filter at all
#: rather than as no fields. The document's own id is the one field every object of
#: every index carries.
_ALWAYS_INCLUDED_SOURCE_FIELD = "id"


class _SourceSelection(NamedTuple):
    """The ``_source`` parameters one read hands Elasticsearch.

    A ``SourceFilter`` narrows in one direction, so at most one of the two is populated
    and the other is ``None``; a read that does not narrow at all leaves both ``None``.
    ``None`` is what carries that to Elasticsearch: both ``Search.source`` and the
    ``get`` API leave out a parameter given as ``None``, so a read passes the pair on as
    it stands and ``_select_source`` alone decides what it holds.

    Attributes:
        includes: Fields to fetch, or ``None`` where the read does not name them.
        excludes: Fields to leave out, or ``None`` where the read leaves out none.
    """

    includes: list[str] | None
    excludes: list[str] | None


class BaseEsRepository(  # pylint: disable=too-many-public-methods
    BaseRepository[EsRepositoryObjectT],
    Generic[EsRepositoryDocumentT, EsRepositoryObjectT],
):
    """Repository for CRUD operations backed by ElasticSearch."""

    # Names this index accepts as sort fields besides the ones it maps, each
    # standing for the fields of its own mapping a sort may order by.  Empty here:
    # an alias table is the vocabulary of one index, and a name every index reserved
    # would make a field literally called that unsortable wherever it is mapped.
    _sort_field_aliases: dict[str, SearchFieldAlias] = {}

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if not cls.__name__.startswith("_"):
            ES_REPOSITORY_TYPES.append(cls)

    def __init__(self, query_builder: QueryBuilder, pubsub_service: PubSubService):
        super().__init__()
        self._query_builder = query_builder
        self._pubsub_service = pubsub_service

    @property
    @abstractmethod
    def _document_type(self) -> type[EsRepositoryDocumentT]:
        pass

    @property
    def _index(self) -> Index:
        return self._document_type._index  # pylint: disable=protected-access

    @property
    def _index_name(self) -> str:
        return self._index._name  # pylint: disable=protected-access

    @property
    def index_name(self) -> str:
        return self._index_name

    @property
    def _elasticsearch(self) -> Elasticsearch:
        return get_connection()

    def _object_to_document(
        self,
        obj: EsRepositoryObjectT,
    ) -> EsRepositoryDocumentT:
        obj_dict = obj.to_es_dict()

        meta = {}
        for meta_field, meta_value in obj.es_meta.model_dump(mode="json").items():
            meta[meta_field] = meta_value

        document = self._document_type(meta, **obj_dict)
        return document

    def _document_to_object(
        self,
        document: EsRepositoryDocumentT,
        source_filter: SourceFilter | None = None,
    ) -> EsRepositoryObjectT:
        """Restore one object from a hit.

        Args:
            source_filter: The filter the read was issued with, carried onto the
                object so that writing it back raises instead of persisting the
                defaults it holds for the fields the filter left out.
        """
        document_dict = document.to_es_dict()
        obj = self._object_type.model_validate(document_dict)
        if source_filter is not None:
            # Assigned only where there is one: this runs per hit of every read,
            # filtered or not, and assignment is validated on these models.
            obj.source_filter = source_filter
        return obj

    def _select_source(self, source_filter: SourceFilter | None) -> _SourceSelection:
        """Resolve a filter into the ``_source`` parameters of one read.

        No filter resolves to the pair that fetches a whole ``_source``, so that every
        read asks this one question whether or not it narrows.

        The check below is over top-level field names, which is as far as
        ``required_source_fields`` reaches.  A filter naming ``a.b`` is the caller's to
        get right: Elasticsearch returns that leaf of ``a`` alone, and a required field
        of ``a`` left unnamed fails inside validation.

        Raises:
            ValueError: when the filter leaves out a field the object cannot be
                validated without, which would make every such read fail deep inside
                validation rather than here.
        """
        if source_filter is None:
            return _SourceSelection(includes=None, excludes=None)
        required = self._object_type.required_source_fields()
        if source_filter.excludes:
            dropped = [field for field in required if field in source_filter.excludes]
            if dropped:
                raise ValueError(
                    f"A read of {self._object_type.__name__} cannot leave out"
                    f" {', '.join(dropped)}: the object does not validate without it."
                )
            return _SourceSelection(
                includes=None, excludes=list(source_filter.excludes)
            )
        return _SourceSelection(
            includes=unique_list(
                [
                    _ALWAYS_INCLUDED_SOURCE_FIELD,
                    *required,
                    *source_filter.includes,
                ]
            ),
            excludes=None,
        )

    def _narrow_search_source(
        self, search: Search[EsRepositoryDocumentT], source_filter: SourceFilter | None
    ) -> Search[EsRepositoryDocumentT]:
        """Apply a filter to a search, which fetches a whole ``_source`` where there is
        none."""
        selection = self._select_source(source_filter)
        return search.source(includes=selection.includes, excludes=selection.excludes)

    def _fetch_field_mappings(self, fields: list[str]) -> _FieldMappings:
        """Read what the index maps the given fields as, in one round trip."""
        return _FieldMappings(
            index_name=self._index_name,
            fields=fields,
            response=self._index.get_field_mapping(
                using=self._elasticsearch, fields=fields
            ),
        )

    @staticmethod
    def _resolve_sort_field(field: str, mappings: _FieldMappings) -> _MappedSortField:
        """Pick the sortable form of one field out of a field-mapping response.

        Raises:
            InvalidSortFieldExceptions: naming why the index cannot sort by it.
        """
        mapping = mappings.mapping_of(field)
        if mapping.mapping_type != "text":
            # A keyword sub-field is ordered under its own name while _source holds
            # the value under the text field it belongs to.
            return _MappedSortField(
                name=field,
                source_path=field.removesuffix(".keyword"),
                mapping_type=mapping.mapping_type,
            )

        # text fields can only be sorted via their keyword sub-field (if existent)
        if mapping.keyword_sub_field_type is None:
            raise InvalidSortFieldExceptions(
                f"Can not sort on text field ('{field}') without keyword multi-field"
            )
        if mapping.keyword_sub_field_type != "keyword":
            raise InvalidSortFieldExceptions(
                f"Can not sort on text field ('{field}'): {field}.keyword"
                " is not of type Keyword"
            )
        return _MappedSortField(
            name=f"{field}.keyword",
            source_path=field,
            mapping_type=mapping.keyword_sub_field_type,
        )

    def _get_alias_sort_field(
        self,
        alias: str,
        alias_fields: SearchFieldAlias,
        sort_direction: SortDirection,
    ) -> SortField:
        """Resolve a search field alias to a sort over one field of the index.

        An alias is an OR over the fields it stands for in a search string, and an OR
        has no order.  The sort takes the first of them this index can actually order
        by, so the order they are declared in is their precedence.

        Raises:
            InvalidSortFieldExceptions: when the alias reaches no field the index can
                order by, the table declaring it a query term alone included.
        """
        if not alias_fields.is_sortable:
            raise InvalidSortFieldExceptions(
                f"Invalid sort field: {alias} (it matches a query only, as none of"
                " the fields it stands for is of a type Elasticsearch can order by)"
            )

        # A text field and its keyword sub-field are two members of the search
        # vocabulary so that both the analysed and the exact form match a query.
        # They are one field to sort on, and _resolve_sort_field picks the half
        # that can be sorted.
        members = unique_list(
            [field.removesuffix(".keyword") for field in alias_fields.fields_to_sort_by]
        )
        mappings = self._fetch_field_mappings(members)

        rejections: list[str] = []
        for member in members:
            try:
                return SortField.from_mapped(
                    self._resolve_sort_field(member, mappings), sort_direction
                )
            except InvalidSortFieldExceptions as ex:
                # An alias only has to reach one of the fields it stands for, so
                # the reason travels as a value until it is known that none did.
                rejections.append(str(ex))

        raise InvalidSortFieldExceptions(
            f"Invalid sort field: {alias} ({'; '.join(rejections)})"
        )

    def _get_sort_by_field(
        self, field: str, sort_direction: SortDirection
    ) -> SortField:
        # Checked before the mapping lookup: _score is not a mapped field, so
        # fetching the mapping for it is a wasted round-trip on every page.
        if field == SCORE_SORT_FIELD:
            return SortField(
                name=field,
                mapping_type=None,
                source_path=field,
                sort_direction=sort_direction,
            )

        alias_fields = self._sort_field_aliases.get(field)
        if alias_fields is not None:
            return self._get_alias_sort_field(field, alias_fields, sort_direction)

        return SortField.from_mapped(
            self._resolve_sort_field(field, self._fetch_field_mappings([field])),
            sort_direction,
        )

    def _apply_sort(
        self,
        search: Search[EsRepositoryDocumentT],
        sort_field: SortField,
    ) -> Search[EsRepositoryDocumentT]:
        """Sort by the given field, breaking ties on sort_unique."""
        sort_options: dict[str, Any] = {"order": sort_field.sort_direction}
        if sort_field.mapping_type == "date":
            # see comment on _DATE_SORT_MISSING_BOUNDS
            sort_options["missing"] = _DATE_SORT_MISSING_BOUNDS[
                sort_field.sort_direction
            ]
        return search.sort(
            {sort_field.name: sort_options},
            # We append "sort_unique" here on purpose, see comment in
            # EsRepositoryObject
            "sort_unique",
        )

    def _apply_page_params(
        self,
        search: Search[EsRepositoryDocumentT],
        pagination_params: PaginationParameters,
        sort_field: SortField,
    ) -> Search[EsRepositoryDocumentT]:
        """Apply sorting, the search_after cursor and the page size for a single page of
        results.

        The page size is capped at what Elasticsearch returns from one search at all:
        a caller deriving it from a configured bound -- as the kNN searches do, from
        how many files one clause may reach -- otherwise turns a large configured value
        into a ``search_phase_execution_exception`` instead of a short page.
        """
        search = self._apply_sort(search=search, sort_field=sort_field)
        if pagination_params.sort_id:
            search = search.extra(
                search_after=pagination_params.sort_id,
            )
        return search.extra(
            size=min(pagination_params.page_size, MAX_PAGE_SIZE),
        )

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    def _paginate_search(
        self,
        search: Search[EsRepositoryDocumentT],
        query: QueryParameters,
        sort_params: SortingParameters,
        pagination_params: PaginationParameters | None,
        per_page_callback: Callable[
            [Response[EsRepositoryDocumentT]], Generator[Any, None, None]
        ],
        scan_page_size: int = DEFAULT_PAGE_SIZE,
        sort_field: SortField | None = None,
    ) -> Generator[Any, None, None]:
        """Runs the given search over several pages and calls the per_page_callback for
        every page.

        Args:
            sort_field: The already resolved sort field, for a caller that needed it
                before the search was built. Resolving one costs a mapping lookup.
        """
        search_after: list[Any] | None = None
        if sort_field is None:
            sort_field = self._get_sort_by_field(
                sort_params.sort_by_field, sort_params.sort_direction
            )

        if pagination_params is not None:
            search = self._apply_page_params(
                search=search,
                pagination_params=pagination_params,
                sort_field=sort_field,
            )
        else:
            # When scanning all results (no pagination_params), _score sorting is
            # non-deterministic: identical scores cause search_after to skip or
            # duplicate documents across pages. Fall back to sort_unique which is
            # guaranteed unique and stable.
            if sort_field.is_score:
                search = search.sort(
                    {"sort_unique": {"order": sort_field.sort_direction}},
                )
            else:
                search = self._apply_sort(search=search, sort_field=sort_field)
            if query.query_id is None:
                query.query_id = self.open_point_in_time(keep_alive=query.keep_alive)
            search = search.extra(size=scan_page_size)

        while True:
            if search_after is not None:
                search = search.extra(search_after=search_after)

            result = self._execute_search_with_query(search=search, query=query)
            page_hits = result.hits

            if len(page_hits) <= 0:
                # no more hits: last page
                break

            yield from per_page_callback(result)

            if pagination_params is not None:
                # pagination set, only returning one page
                break

            last_hit = page_hits.hits[-1]  # type: ignore
            search_after = last_hit.sort

    def _get_search_by_query(
        self,
        query: QueryParameters,
        full_highlight_context: bool = False,
        with_highlight: bool = True,
    ) -> Search[EsRepositoryDocumentT]:
        search: Search[EsRepositoryDocumentT] = self._document_type.search(
            using=self._elasticsearch
        )

        # Highlighting every field is expensive, so searches that fetch hits
        # without rendering snippets can opt out of it.
        if with_highlight:
            search = search.highlight_options(
                order="score",
                pre_tags=["<highlight>"],
                post_tags=["</highlight>"],
            )
            if full_highlight_context:
                search = search.highlight("*", number_of_fragments=0)
            else:
                search = search.highlight("*")

        query_string = self._query_builder.build(query)
        search = search.query(
            "query_string",
            query=query_string,
            default_operator="AND",
            # Be lenient because the index-level default fields are set dynamically
            # (index.query.default_field). Those fields can span multiple data types
            # (text, numeric, boolean, date), and query_string parsing would otherwise
            # fail when a term is incompatible with a field's type.
            lenient=True,
        )

        return search

    def _send_file_update_message_by_id(self, id_: UUID):
        file_id = str(id_)
        self._pubsub_service.publish_message(
            PubSubMessage(channel=file_id, message=MessageFileUpdate(fileId=file_id)),
        )

    def open_point_in_time(
        self,
        keep_alive: KeepAlive = DEFAULT_PIT_KEEPALIVE,
    ) -> str:
        point_in_time = self._elasticsearch.open_point_in_time(
            index=self._index_name, keep_alive=keep_alive
        )
        point_in_time_id: str = point_in_time["id"]
        return point_in_time_id

    def get_by_id(
        self, id_: UUID, source_filter: SourceFilter | None = None
    ) -> EsRepositoryObjectT | None:
        """Load one object by its id.

        Args:
            source_filter: When given, narrows the fetched ``_source`` to the fields
                it names.  The object that comes back is partial and cannot be
                written -- see ``SourceFilter``.
        """
        selection = self._select_source(source_filter)
        try:
            document = self._document_type.get(
                str(id_),
                using=self._elasticsearch,
                source_includes=selection.includes,
                source_excludes=selection.excludes,
            )
        except NotFoundError:
            return None
        if document is None:
            return document
        obj = self._document_to_object(document, source_filter=source_filter)
        return obj

    def get_by_deduplication_fingerprint(
        self, deduplication_fingerprint: str
    ) -> EsRepositoryObjectT | None:
        search: Search[EsRepositoryDocumentT] = self._document_type.search(
            using=self._elasticsearch
        )
        search = search.query(
            "match",
            deduplication_fingerprint=deduplication_fingerprint,
        )
        response = search.execute()
        if len(response) <= 0:
            return None
        if len(response) > 1:
            logger.warning(
                "deduplication_fingerprint (%s) not unique.", deduplication_fingerprint
            )
        document = response[0]
        obj = self._document_to_object(document)
        return obj

    def get_by_query(
        self,
        query: QueryParameters,
        pagination_params: PaginationParameters,
        sort_params: SortingParameters | None = None,
    ) -> QuerySearchResult[EsRepositoryObjectT]:
        """Search for objects with the provided query."""
        gen = self.get_generator_by_query(query, pagination_params, sort_params)

        objs = list(gen)
        return QuerySearchResult[EsRepositoryObjectT](
            objs=objs,
            total=len(objs),
        )

    def get_page_by_query(
        self,
        query: QueryParameters,
        pagination_params: PaginationParameters,
        sort_params: SortingParameters | None = None,
        source_filter: SourceFilter | None = None,
        leading_snippet_highlight: LeadingSnippetHighlight | None = None,
    ) -> PagedSearchResult[EsRepositoryObjectT]:
        """Return one page of results with the true ES total hit count.

        Unlike get_by_query, whose ``total`` is the size of the returned page, the
        returned ``total_hits`` is the exact number of matching documents across all
        pages (cutoff by ES at 10k). One document beyond the page is fetched so that
        ``has_more`` is exact even when the result set size is a multiple of the page size.

        Args:
            source_filter: When given, narrows the fetched ``_source``.  The objects
                on the page are then partial and cannot be written -- see
                ``SourceFilter``.
            leading_snippet_highlight: When given, the field gets a highlight that
                falls back to the start of the field, see LeadingSnippetHighlight.
        """
        sort_params = sort_params or SortingParameters()
        # has_more is answered from a hit fetched beyond the page, so a page size
        # below one would report a further page with no cursor to reach it with.
        # The upper bound is what ES returns in a single search at all.
        page_size = min(max(pagination_params.page_size, 1), MAX_PAGE_SIZE - 1)
        search = self._get_search_by_query(query=query)
        search = self._narrow_search_source(search, source_filter)
        if leading_snippet_highlight is not None:
            # Registered after the wildcard highlight of _get_search_by_query so
            # that this field's options win over the ones inherited from "*".
            search = search.highlight(
                leading_snippet_highlight.field,
                no_match_size=leading_snippet_highlight.max_chars,
            )
        search = self._apply_page_params(
            search=search,
            # +1 to detect whether more pages exist
            pagination_params=pagination_params.model_copy(
                update={"page_size": page_size + 1}
            ),
            sort_field=self._get_sort_by_field(
                sort_params.sort_by_field, sort_params.sort_direction
            ),
        )
        result = self._execute_search_with_query(search=search, query=query)
        hits = list(result.hits)
        page = hits[:page_size]
        return PagedSearchResult(
            objs=[
                self._document_to_object(hit, source_filter=source_filter)
                for hit in page
            ],
            total_hits=result.hits.total.value,  # type: ignore[attr-defined]
            count_relation=result.hits.total.relation,  # type: ignore[attr-defined]
            # Derived from the page actually returned, so has_more can never
            # disagree with next_sort_id.
            has_more=len(hits) > len(page),
            next_sort_id=list(page[-1].meta.sort) if page else None,
        )

    # pylint:disable=duplicate-code
    def get_generator_by_query(
        self,
        query: QueryParameters,
        pagination_params: PaginationParameters | None = None,
        sort_params: SortingParameters | None = None,
    ) -> Generator[EsRepositoryObjectT, None, None]:
        if sort_params is None:
            sort_params = SortingParameters()

        search = self._get_search_by_query(query=query)

        def page_handler(result: Response[EsRepositoryDocumentT]):
            for hit in result.hits:
                yield self._document_to_object(hit)

        yield from self._paginate_search(
            search=search,
            query=query,
            sort_params=sort_params,
            pagination_params=pagination_params,
            per_page_callback=page_handler,
        )

    def get_id_generator_by_query(
        self,
        query: QueryParameters,
        pagination_params: PaginationParameters | None = None,
        sort_params: SortingParameters | None = None,
    ) -> Generator[EsIdObject, None, None]:
        if sort_params is None:
            sort_params = SortingParameters()

        # No highlighting: this generator yields ids and the sort cursor, and the
        # source filter below cannot stop a highlighter from loading each hit's
        # full field values server-side.
        search = self._get_search_by_query(query=query, with_highlight=False)

        sort_field = self._get_sort_by_field(
            sort_params.sort_by_field, sort_params.sort_direction
        )
        # limit fields to fetch to just the one the sort value is read from
        search = search.source(includes=[sort_field.source_path], excludes=[])

        def page_handler(result: Response[EsRepositoryDocumentT]):
            for hit in result.hits:
                document: EsRepositoryDocumentT = hit
                document_dict = document.to_es_dict()
                document_dict.update(
                    {"sort_value": _sort_value_of(document_dict, sort_field)}
                )
                document_dict.update({"sort": hit.meta.sort})
                yield EsIdObject.model_validate(document_dict)

        yield from self._paginate_search(
            search=search,
            query=query,
            sort_params=sort_params,
            pagination_params=pagination_params,
            per_page_callback=page_handler,
            scan_page_size=_ID_SCAN_PAGE_SIZE,
            sort_field=sort_field,
        )

    def _execute_search_with_query(
        self, search: Search[EsRepositoryDocumentT], query: QueryParameters
    ) -> Response[EsRepositoryDocumentT]:
        if query.query_id is None:
            return search.execute()
        try:
            return (
                search.index()  # Remove index: pit requests run against no index
                .extra(pit={"id": query.query_id, "keep_alive": query.keep_alive})
                .execute()
            )
        except NotFoundError as exc:
            # Returned when the PIT for the query is not found, so it has expired.
            # Opening a fresh one here and retrying would answer with a page read
            # against a different snapshot than the caller's cursor refers to, which
            # is why this is reported instead. See PointInTimeExpiredError.
            logger.info("Point-in-time for query %s expired", query)
            raise PointInTimeExpiredError() from exc

    def count_by_query(self, query: QueryParameters) -> int:
        """Counts the number of files returned by the given query."""
        # search.count() is not pit aware so we use a query instead
        search = self._get_search_by_query(query=query)
        search = search[0:0]  # do not fetch hits
        # Make ES count fetch the actual total values, which the query would match.
        search = search.extra(track_total_hits=True)

        result = self._execute_search_with_query(search=search, query=query)
        # Cf. https://github.com/elastic/elasticsearch-dsl-py/issues/1897
        return result.hits.total.value  # type: ignore

    def exists_by_query(self, query: QueryParameters) -> bool:
        """Whether the query matches anything at all.

        `track_total_hits=1` lets Elasticsearch stop at the first match, where
        `count_by_query`'s exact total enumerates every matching document. A caller that
        only compares the count against zero asks for one bit and should pay for one
        bit.
        """
        search = self._get_search_by_query(query=query)
        search = search[0:0]  # do not fetch hits
        search = search.extra(track_total_hits=1)

        result = self._execute_search_with_query(search=search, query=query)
        return result.hits.total.value > 0  # type: ignore

    def count_and_score_stats_by_query(self, query: QueryParameters) -> QueryScoreStats:
        """Counts matching files and returns score statistics from the top hits."""
        search = self._get_search_by_query(query=query)
        search = search[0:_SCORE_SAMPLE_SIZE]
        search = search.extra(track_total_hits=True)

        result = self._execute_search_with_query(search=search, query=query)
        total: int = result.hits.total.value  # type: ignore
        max_score: float | None = result.hits.max_score  # type: ignore[attr-defined]
        scores: list[float] = [  # type: ignore[attr-defined]
            hit.meta.score for hit in result.hits if hit.meta.score is not None
        ]
        avg_score = sum(scores) / len(scores) if scores else None
        return QueryScoreStats(total=total, max_score=max_score, avg_score=avg_score)

    def is_file_storage_service_id_referenced(self, service_id: UUID) -> bool:
        """Return True if service_id is referenced by any FileStorageLazyBytes field in
        this repository's index."""
        paths = list(
            iter_field_paths_by_type(
                self._object_type, FileStorageLazyBytes, suffix=".service_id"
            )
        )
        if not paths:
            return False
        return (
            Search(using=self._elasticsearch, index=self._index_name)
            .filter(
                "bool",
                should=[
                    Q("term", **{p.replace(".", "__"): str(service_id)}) for p in paths
                ],
                minimum_should_match=1,
            )
            .count()
            > 0
        )

    def get_by_id_with_query(
        self,
        id_: UUID,
        query: QueryParameters,
        full_highlight_context: bool,
        source_filter: SourceFilter | None = None,
    ) -> EsRepositoryObjectT | None:
        """Load details of an object, includes highlights based on the query.

        Args:
            source_filter: When given, narrows the fetched ``_source``.  The object
                that comes back is then partial and cannot be written -- see
                ``SourceFilter``.  Highlights are unaffected: Elasticsearch
                highlights from the index, not from the ``_source`` it ships.
        """
        search: Search[EsRepositoryDocumentT] = self._get_search_by_query(
            query=query, full_highlight_context=full_highlight_context
        )
        search = search.filter("term", _id=str(id_))
        search = self._narrow_search_source(search, source_filter)
        result = self._execute_search_with_query(search=search, query=query)
        if len(result.hits) < 1:
            return None
        return self._document_to_object(result.hits[0], source_filter=source_filter)

    def save(self, obj: EsRepositoryObjectT):
        """Persists the object and updates its ES metadata in-place."""
        document = self._object_to_document(obj)
        document.save(refresh="wait_for", using=self._elasticsearch)

        # Update object metadata
        new_obj = self._document_to_object(document)
        obj.es_meta = new_obj.es_meta

        self._send_file_update_message_by_id(obj.id_)

    def update(
        self,
        obj: EsRepositoryObjectT,
        include: IncEx | None = None,
        exclude: IncEx | None = None,
    ):
        """Update the object and updates its ES metadata in-place."""
        document = self._object_to_document(obj)
        es_dict = obj.to_es_dict(include=include, exclude=exclude)

        # Build update kwargs with optimistic concurrency control
        update_kwargs: dict[str, Any] = {
            "using": self._elasticsearch,
            "refresh": "wait_for",
        }
        if obj.es_meta.seq_no is not None and obj.es_meta.primary_term is not None:
            update_kwargs["if_seq_no"] = obj.es_meta.seq_no
            update_kwargs["if_primary_term"] = obj.es_meta.primary_term

        document.update(**es_dict, **update_kwargs)

        # Update object metadata
        new_obj = self._document_to_object(document)
        obj.es_meta = new_obj.es_meta

        self._send_file_update_message_by_id(obj.id_)

    def bulk_save(
        self, objects: Sequence[EsRepositoryObjectT]
    ) -> Iterator[BulkOperationResult]:
        """Persist multiple objects using ES streaming bulk API."""
        if not objects:
            return

        actions = []
        for obj in objects:
            doc = self._object_to_document(obj)
            action: dict[str, Any] = {
                "_op_type": "index",
                "_index": self._index._name,  # pylint: disable=protected-access
                "_id": str(obj.id_),
                "_source": doc.to_dict(),
            }
            # Add optimistic concurrency if available
            if obj.es_meta.seq_no is not None and obj.es_meta.primary_term is not None:
                action["if_seq_no"] = obj.es_meta.seq_no
                action["if_primary_term"] = obj.es_meta.primary_term
            actions.append(action)

        # streaming_bulk yields results in same order as input actions
        for obj, (ok, item) in zip(
            objects,
            streaming_bulk(
                self._elasticsearch,
                actions,
                raise_on_error=False,
                raise_on_exception=False,
                refresh="wait_for",
            ),
        ):
            _op_type, info = item.popitem()

            if ok:
                # Update object's es_meta with new seq_no/primary_term
                obj.es_meta.seq_no = info.get("_seq_no")
                obj.es_meta.primary_term = info.get("_primary_term")
                self._send_file_update_message_by_id(obj.id_)
                yield BulkOperationResult(object_id=obj.id_, success=True)
            else:
                yield BulkOperationResult(
                    object_id=obj.id_,
                    success=False,
                    error=RepositoryBulkSaveError(f"Bulk save failed: {info}"),
                )

    def delete_by_id(self, id_: UUID) -> bool:
        """Delete a document by ID.

        Returns:
            True if the document was deleted, False if it didn't exist.
        """
        try:
            document = self._document_type({"_id": id_})
            document.delete(using=self._elasticsearch, refresh="wait_for")
            self._send_file_update_message_by_id(id_)
            return True
        except NotFoundError:
            return False

    def count(self) -> int:
        """Count all documents in this index."""
        search = self._document_type.search(using=self._elasticsearch)
        search = search[0:0].extra(track_total_hits=True)
        response = search.execute()
        return response.hits.total.value  # type: ignore

    def flush(self) -> None:
        """Delete all documents in this index."""
        search = self._document_type.search(using=self._elasticsearch)
        search = search.query("match_all")
        search.params(refresh=True).delete()

    def init(self):
        with self._temporarily_closed_index():
            mapping_settings: dict[str, object] = {
                # When reinit() reindexes into a new index with updated mappings, a
                # document whose stored value is incompatible with the new field type
                # would otherwise be dropped entirely. With ignore_malformed=True, ES
                # silently skips the offending field and still indexes the rest of the
                # document (best-effort preservation).
                "ignore_malformed": True,
            }
            # ES 9.2+ excludes dense_vector fields from _source by default. The
            # persister re-reads documents from ES and expects the full document;
            # without the vectors in _source it would write them back empty,
            # permanently deleting them.
            #
            # exclude_source_vectors is a final (immutable) index setting — ES
            # rejects it in PUT _settings even if the value is unchanged. Only
            # include it when the index does not yet exist (creation) or when the
            # current value is wrong (this will intentionally fail, surfacing that
            # the index must be recreated).
            if not self._index.exists(using=self._elasticsearch):
                mapping_settings["exclude_source_vectors"] = False
            else:
                current = self._elasticsearch.indices.get_settings(
                    index=self._index_name
                )[self._index_name]["settings"]
                current_value = (
                    current.get("index", {})
                    .get("mapping", {})
                    .get("exclude_source_vectors")
                )
                if current_value != "false":
                    raise RuntimeError(
                        f"Index {self._index_name!r} has "
                        f"exclude_source_vectors={current_value!r} but Loom "
                        f"requires 'false'. This is a final index setting that "
                        f"cannot be updated — the index must be recreated."
                    )
            # set settings before initializing
            self._index.settings(
                query={"default_field": self._document_type.get_default_fields()},
                mapping=mapping_settings,
            )
            # initialize
            self._document_type.init(using=self._elasticsearch)

    @contextmanager
    def _temporarily_closed_index(self) -> Generator[None, None, None]:
        """Close the index for the duration of the block, reopening it afterwards.

        Guarantees the index is reopened even if an exception is raised inside the
        block.

        This is a workaround for a gap in elasticsearch-py's Index.save(): it uses the
        old close-manually -> put_settings -> open-manually pattern instead of the
        put_settings(reopen=True) API introduced in ES 8.12, which handles the
        close/update/open atomically. Without closing the index first, ES rejects
        put_settings with non-dynamic settings (e.g. analysis) on open indices with a
        BadRequestError. There is currently no upstream issue or PR tracking this in
        elastic/elasticsearch-py.
        """
        if self._index.exists(using=self._elasticsearch) and not self._index.is_closed(
            using=self._elasticsearch
        ):
            self._close_index_blocking()
        try:
            yield
        finally:
            self._open_index_blocking()

    def _close_index_blocking(self) -> None:
        """Close the index, polling until cluster state confirms it is closed.

        Falls back to polling is_closed() if shards_acknowledged is False in the close
        response. Note: the semantics of shards_acknowledged for indices.close() are not
        clearly documented by Elasticsearch.
        """
        close_response = self._index.close(using=self._elasticsearch)
        if not close_response.get("shards_acknowledged", True):
            deadline = time.time() + INDEX_CLOSE_TIMEOUT_S
            while not self._index.is_closed(using=self._elasticsearch):
                if time.time() > deadline:
                    raise TimeoutError(
                        f"Index {self._index_name!r} did not close within timeout"
                    )
                time.sleep(INDEX_CLOSE_POLL_INTERVAL_S)

    def _open_index_blocking(self) -> None:
        """Open the index and wait until it is healthy."""
        self._index.open(using=self._elasticsearch)
        self._wait_for_index_green(self._index_name)

    def _wait_for_index_green(
        self,
        index_name: str,
        timeout_s: float = INDEX_GREEN_TIMEOUT_S,
        poll_interval_s: float = INDEX_GREEN_POLL_INTERVAL_S,
    ) -> None:
        """Poll an index's health until it has allocated its shards.

        Elasticsearch answers each poll immediately, which keeps the wait bounded by
        ``timeout_s``. Letting Elasticsearch do the waiting instead, through
        ``wait_for_status``, holds a single request open for as long as allocation
        takes, and the client abandons it after ``settings.es_timeout`` seconds whatever
        timeout the request itself carries.
        """
        deadline = time.time() + timeout_s
        while True:
            status = self._elasticsearch.cluster.health(index=index_name)["status"]
            if status == "green":
                return
            if time.time() > deadline:
                raise TimeoutError(
                    f"Index {index_name!r} did not reach green within "
                    f"{timeout_s}s (status: {status!r})"
                )
            time.sleep(poll_interval_s)

    def reinit(self) -> ReinitOutcome:
        if not self._index.exists(using=self._elasticsearch):
            # Index does not yet exist: create fresh
            self.init()

            return ReinitOutcome(backup_index=self._index_name, reindex_task=None)

        clone_index_name = f"{self._index_name}-reindex-{time.time()}"

        backup_index_name = self._clone_into_backup(clone_index_name)
        # Delete original index
        self._index.delete(using=self._elasticsearch)

        # Re-create new index
        self.init()
        # Re-index all data
        response = self._elasticsearch.reindex(
            source={"index": clone_index_name},
            dest={"index": self._index_name},
            wait_for_completion=False,
            timeout=INDEX_OPERATION_TIMEOUT,
        )

        return ReinitOutcome(
            backup_index=backup_index_name, reindex_task=response.get("task")
        )

    def _clone_into_backup(self, clone_index_name: str) -> str:
        """Clone the index, discarding a clone that a failure leaves half built.

        The clone becomes the only copy of the data the moment the original index is
        deleted. Up to that point it holds nothing the original does not, so an attempt
        that does not get there leaves nothing worth keeping.
        """
        cloned = False
        try:
            backup_index_name = self.backup_index(clone_index_name)
            cloned = True
            return backup_index_name
        finally:
            if not cloned:
                self._discard_clone_index(clone_index_name)

    def _discard_clone_index(self, clone_index_name: str) -> None:
        """Delete a clone index, keeping the error of whatever abandoned it."""
        try:
            self._elasticsearch.indices.delete(
                index=clone_index_name, ignore_unavailable=True
            )
        except (ApiError, TransportError):
            logger.warning(
                "Could not delete the clone index %r of an unfinished reinit",
                clone_index_name,
            )

    def get_mapping(self) -> dict[str, Any]:
        return self._index.get_mapping()[self._index_name]["mappings"]

    @contextmanager
    def make_index_readonly(self) -> Generator[None, None, None]:
        def set_index_readonly(readonly: bool):
            self._elasticsearch.indices.put_settings(
                settings={"index.blocks.write": readonly}, index=self._index_name
            )

        set_index_readonly(True)
        try:
            yield
        finally:
            set_index_readonly(False)

    def backup_index(self, backup_index_name: str | None = None) -> str:
        index_settings = self._elasticsearch.indices.get_settings(
            index=self._index_name
        )[self._index_name]["settings"]

        # overwrite default for backup index
        index_settings = {
            **index_settings,
            **{
                "index": {
                    "number_of_replicas": 0,
                }
            },
        }

        if backup_index_name is None:
            backup_index_name = f"{self._index_name}-backup-{time.time()}"

        with self.make_index_readonly():
            # Copy all data to temp-index
            self._elasticsearch.indices.clone(
                index=self._index_name,
                target=backup_index_name,
                settings=index_settings,
            )
            # Wait for the clone operation to complete
            self._wait_for_index_green(backup_index_name)

        return backup_index_name

    def get_index_health(self) -> ObjectApiResponse[Any]:
        return self._elasticsearch.cluster.health(index=self._index_name)


class ExcludeFromDefaultFields:
    """Wraps an elasticsearch-dsl field and marks it as excluded from the index's
    default search fields (``index.query.default_field``).

    Usage::

        class MyDocument(_EsRepositoryDocument):
            raw_bytes = ExcludeFromDefaultFields(Binary())
    """

    def __new__(cls, field):  # type: ignore[misc]
        field._exclude_from_default_fields = True
        return field


def is_excluded_from_default_fields(field: str, cls: type[DocumentBase]) -> bool:
    """Check if a field is marked as excluded from default fields.

    Args:
        field: The field name to check.
        cls: The class to inspect.
    Returns:
        True if the field or any of its parent fields are marked as excluded
        from default fields, False otherwise.
    """
    # pylint: disable=protected-access
    parts = field.split(".")
    if hasattr(cls._doc_type.mapping[parts[0]], "_exclude_from_default_fields"):
        if cls._doc_type.mapping[parts[0]]._exclude_from_default_fields:
            return True
    if len(parts) > 1:
        if hasattr(cls._doc_type.mapping[parts[0]], "_doc_class"):
            return is_excluded_from_default_fields(
                ".".join(parts[1:]), cls._doc_type.mapping[parts[0]]._doc_class
            )
    return False


# A list of all known elasticsearch repositories
ES_REPOSITORY_TYPES: list[type[BaseEsRepository]] = []
