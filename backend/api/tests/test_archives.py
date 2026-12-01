from uuid import uuid4

from common.archive.archive_repository import (
    Archive,
    ArchiveNotFoundException,
    StoredArchive,
)
from common.dependencies import (
    get_archive_repository,
    get_archive_scheduling_service,
    get_file_storage_service,
    get_task_scheduling_service,
)
from common.services.lazybytes_service import FileStorageLazyBytes, LazyBytes
from common.services.query_builder import QueryParameters
from common.services.task_scheduling_service import (
    IndexingPriority,
    UpdateArchiveRequest,
)
from fastapi.testclient import TestClient

from api.models.archives_model import ArchivesModel
from api.routers.archives import ArchiveCreatedResponse, ArchiveRequest


def test_create_archive_with_empty_query_fails(client: TestClient):
    # query is required -> bad request
    response = client.post("/v1/archive", json={})
    assert response.status_code == 422


def test_create_archive(
    client: TestClient,
):
    query = QueryParameters(query_id="0123456789", search_string="*")
    test_note = 'Berlin - "quoted" :)) 😂\nsecond line\ttab'
    archive_request = ArchiveRequest(query=query, note=test_note)

    archive = Archive(query=query)
    get_archive_scheduling_service().create_archive.return_value = archive

    response = client.post("/v1/archive", json=archive_request.model_dump())
    response.raise_for_status()
    assert response.status_code == 201
    archive_create_response = ArchiveCreatedResponse.model_validate(response.json())
    assert archive_create_response.archive_id == archive.id_

    get_archive_scheduling_service().create_archive.assert_called_once_with(
        query=query, note=test_note
    )


def test_archive_get_all(client: TestClient):
    query = QueryParameters(query_id="0123456789", search_string="*")
    test_note = 'Berlin - "quoted" :)) 😂\nsecond line\ttab'

    archive1 = Archive(query=query, note=test_note)
    archive2 = Archive(query=query)
    get_archive_repository().get_generator_by_query.return_value = [archive1, archive2]
    get_archive_repository().open_point_in_time.return_value = "0123456789"

    response = client.get("/v1/archive")
    assert response.status_code == 200
    archives = ArchivesModel.model_validate(response.json())
    assert len(archives.hits) == 2
    assert archives.found == 2
    assert archives.total == 2
    assert archives.hits[0].file_id == archive1.id_
    assert archives.hits[1].file_id == archive2.id_
    assert archives.hits[0].meta.note == test_note


def test_download_archive(client: TestClient):
    query = QueryParameters(query_id="0123456789", search_string="*")
    content = [b"file content", b"and", b"another", b"chunk"]
    content_encrypted = [b"encrypted file content", b"and", b"another", b"chunk"]
    archive = Archive(
        query=query,
        plain_file=StoredArchive(
            storage_data=LazyBytes(service_id=str(uuid4())),
            sha256="",
            size=len(content),
        ),
        encrypted_file=StoredArchive(
            storage_data=LazyBytes(service_id=str(uuid4())),
            sha256="",
            size=len(content_encrypted),
        ),
    )
    get_archive_repository().get_by_id.return_value = archive

    # Test encrypted:
    get_file_storage_service().load_generator.return_value = (
        content_chunk for content_chunk in content_encrypted
    )
    response = client.get(f"/v1/archive/{archive.id_}")
    assert response.status_code == 200
    assert response.content == b"".join(content_encrypted)

    # Test not encrypted:
    get_file_storage_service().load_generator.return_value = (
        content_chunk for content_chunk in content
    )
    response = client.get(f"/v1/archive/{archive.id_}?encrypted=false")
    assert response.status_code == 200
    assert response.content == b"".join(content)


def test_import_archive_is_dispatched_as_interactive_work(client: TestClient):
    """The band travels on the request, which is what the plain-file fallback reads:

    a blob that is not an importable archive is the likely case for a human who uploaded
    a zip, and it must not drop to the crawler's background band.
    """
    get_file_storage_service().from_file.return_value = FileStorageLazyBytes(
        service_id=str(uuid4())
    )

    response = client.post(
        "/v1/archive/import", files={"file": ("export.zip", b"not an archive")}
    )

    assert response.status_code == 202
    request = get_task_scheduling_service().dispatch_index_archive.call_args.args[0]
    assert request.priority == IndexingPriority.INTERACTIVE_ACTION


def test_hide_archive(client: TestClient):
    query = QueryParameters(query_id="0123456789", search_string="*")
    archive = Archive(query=query)

    request = UpdateArchiveRequest(hidden=True)

    get_archive_scheduling_service().update_archive.return_value = None

    response = client.put(f"/v1/archive/{archive.id_}", json=request.model_dump())

    assert response.status_code == 202
    get_archive_scheduling_service().update_archive.assert_called_once_with(
        archive.id_, request
    )


def test_delete_archive(client: TestClient):
    query = QueryParameters(query_id="0123456789", search_string="*")
    archive = Archive(query=query)

    get_archive_scheduling_service().delete_archive.return_value = None

    response = client.delete(f"/v1/archive/{archive.id_}")

    assert response.status_code == 202
    get_archive_scheduling_service().delete_archive.assert_called_once_with(archive.id_)


def test_delete_archive_not_found(client: TestClient):
    query = QueryParameters(query_id="0123456789", search_string="*")
    archive = Archive(query=query)

    get_archive_scheduling_service().delete_archive.side_effect = (
        ArchiveNotFoundException("No archive found")
    )

    response = client.delete(f"/v1/archive/{archive.id_}")

    assert response.status_code == 404
