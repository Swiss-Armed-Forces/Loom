"""What each `/v1/files` route's read fetches.

Every filter here narrows `_source`, so a field a route reads but does not name comes
back as its default and the reply is wrong rather than the read failing. Elasticsearch
answers a path that names nothing the same way, so neither mistake is visible anywhere
near the filter: these tests put the filter back in front of the route it belongs to,
and check each path against the model it is read from.
"""

from typing import Any
from uuid import uuid4

import pytest
from common.dependencies import get_file_repository, get_file_storage_service
from common.file.file_repository import (
    PREVIEW_FIELDS_REGISTRY,
    Attachment,
    Embedding,
    File,
    FilePurePath,
    TikaMeta,
    TranslatedLanguage,
)
from common.models.es_repository import SourceFilter
from common.services.lazybytes_service import LazyBytes
from common.utils.pydantic_field_paths import resolves_on_model
from fastapi.testclient import TestClient

from api.routers.files import (
    _FILE_DETAIL_SOURCE_FILTER,
    _FILE_DOWNLOAD_SOURCE_FILTER,
    _MINIMAL_SOURCE_FILTER,
    _preview_source_filter,
)


def _fully_populated_file() -> File:
    """A file carrying a distinguishable value in every field a preview reads.

    A field left at its default here would make the comparison below pass whether or not
    the preview's source filter fetches it. The two MIME pairs disagree on purpose:
    `mime_type` and `mime_type_group` fall back from the tika pair to the magic one, so
    with the same value in both, dropping either pair from the filter stays invisible.
    Giving them different values makes dropping the tika pair observable; the magic pair
    stays unobservable while the tika one is set, which is what the fallback means.
    """
    return File(
        full_name=FilePurePath("/path/to/report.pdf"),
        source="test-source",
        sha256="4e07408562bed",
        size=4096,
        parent_id=uuid4(),
        tags=["a-tag"],
        flagged=True,
        hidden=True,
        seen=True,
        content_truncated=True,
        content="the extracted text",
        storage_data=LazyBytes(service_id=str(uuid4())),
        thumbnail_data=LazyBytes(service_id=str(uuid4())),
        thumbnail_total_frames=7,
        attachments=[Attachment(id=uuid4(), name="attached.txt")],
        is_spam=True,
        attachments_skipped=True,
        detected_language="de",
        state="done",
        tika_file_type="application/pdf",
        tika_mime_type_group="application",
        magic_file_type="text/plain",
        magic_mime_type_group="text",
        translation=TranslatedLanguage(text="the translation"),
        summary="the summary",
        image_description="the image description",
        yara_tags=["a-rule"],
        tika_meta=TikaMeta.model_validate(
            {
                "dc:title": "The Title",
                "dc:description": "The Description",
                "dc:subject": "The Subject",
                "dc:creator": "The Creator",
                "dcterms:created": "2026-01-01T00:00:00Z",
                "dcterms:modified": "2026-01-02T00:00:00Z",
                "Message-From": "from@example.com",
                "Message-To": "to@example.com",
                "Message-Cc": "cc@example.com",
            }
        ),
        embeddings=[Embedding(vector=[0.1, 0.2], text="a chunk")],
    )


def _as_narrowed_read(file: File, source_filter: SourceFilter) -> File:
    """The file a read filtered by `source_filter` builds.

    Mirrors what Elasticsearch does with `_source_includes`: the paths the filter names
    are kept, everything else is dropped, and each dropped field falls back to its
    default on the model. The repository adds the fields a `File` does not validate
    without, so they are added here too.

    The walk goes one level deep and expects a dict at the head of a dotted path, which
    `_source_includes` does not: `a.b.c` returns the one leaf of `a.b`, and a path
    through a list of models returns that leaf of every element. Asserted rather than
    implemented, because no filter here names such a path.
    """
    assert all(path.count(".") <= 1 for path in source_filter.includes)
    source = file.to_es_dict()
    narrowed: dict[str, Any] = {}
    for path in [*File.required_source_fields(), *source_filter.includes]:
        head, _, leaf = path.partition(".")
        if head not in source:
            continue
        if not leaf:
            narrowed[head] = source[head]
        elif isinstance(source[head], dict) and leaf in source[head]:
            narrowed.setdefault(head, {})[leaf] = source[head][leaf]
    narrowed_file = File.model_validate(narrowed)
    # Metadata rather than `_source`, so a filter never touches it, and the preview
    # reads its id and highlights from here.
    narrowed_file.es_meta = file.es_meta
    # What a real filtered read stamps on, and what makes a write of the result raise
    # rather than persist the defaults the narrowing left behind.
    narrowed_file.source_filter = source_filter
    return narrowed_file


def test_get_preview_fetches_every_field_it_reads(client: TestClient):
    """The preview names the `_source` fields it wants, so a field it reads but does not
    name comes back as a default and the reply is quietly wrong."""
    file = _fully_populated_file()
    params = {"query_id": "0123456789"}

    get_file_repository().get_by_id_with_query.return_value = file
    complete_response = client.get(f"/v1/files/{file.id_}/preview", params=params)

    get_file_repository().get_by_id_with_query.return_value = _as_narrowed_read(
        file, _preview_source_filter(None)
    )
    narrowed_response = client.get(f"/v1/files/{file.id_}/preview", params=params)

    assert complete_response.status_code == 200
    assert narrowed_response.status_code == 200
    from_complete_document = complete_response.json()
    # The fixture is only a guard while it populates every registry field, which the
    # registry grows by annotation rather than by anyone editing this test.
    assert from_complete_document["fields"].keys() == PREVIEW_FIELDS_REGISTRY.keys()
    assert narrowed_response.json() == from_complete_document


def test_get_preview_reads_only_the_fields_the_request_asked_for(client: TestClient):
    """`content` is capped at TIKA_MAX_TEXT_SIZE and the reply ships at most
    FIELD_PREVIEW_LENGTH of it, so fetching it for a request that named other fields
    spends the document's bulk on nothing."""
    file = _fully_populated_file()
    get_file_repository().get_by_id_with_query.return_value = file

    response = client.get(
        f"/v1/files/{file.id_}/preview",
        params={"query_id": "0123456789", "fields": ["summary"]},
    )

    assert response.status_code == 200
    source_filter = get_file_repository().get_by_id_with_query.call_args.kwargs[
        "source_filter"
    ]
    assert "summary" in source_filter.includes
    assert "content" not in source_filter.includes
    assert "translation.text" not in source_filter.includes


@pytest.mark.parametrize(
    "source_filter",
    [
        _MINIMAL_SOURCE_FILTER,
        _FILE_DOWNLOAD_SOURCE_FILTER,
        _FILE_DETAIL_SOURCE_FILTER,
        _preview_source_filter(None),
    ],
)
def test_file_source_filters_name_fields_a_file_has(source_filter: SourceFilter):
    """Elasticsearch answers a path that names nothing by leaving the field out, so a
    typo in one is a field quietly missing from every reply the route builds."""
    for path in [*source_filter.includes, *source_filter.excludes]:
        assert resolves_on_model(File, path), path


def test_download_file_streams_a_narrowed_read(client: TestClient):
    """The download reads a filtered `File`, so a path missing from the filter is a 404
    or a wrong `Content-Length` rather than a failure anywhere near the filter."""
    file = _fully_populated_file()
    content = b"the file bytes"
    get_file_repository().get_by_id.return_value = _as_narrowed_read(
        file, _FILE_DOWNLOAD_SOURCE_FILTER
    )
    get_file_storage_service().load_generator.return_value = iter([content])

    response = client.get(f"/v1/files/{file.id_}/download")

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["Content-Length"] == str(file.size)
