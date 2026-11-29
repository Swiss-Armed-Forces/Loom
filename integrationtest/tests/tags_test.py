import requests
from api.routers.files import AddTagsRequest
from api.routers.tags import AddTagsByQueryRequest, AllTags, RemoveTagsByQueryRequest
from common.file.file_repository import Tag
from common.services.query_builder import QueryParameters

from utils.consts import FILES_ENDPOINT, REQUEST_TIMEOUT, TAGS_ENDPOINT
from utils.fetch_from_api import (
    fetch_files_from_api,
    fetch_query_id,
    get_file_preview_by_name,
)
from utils.upload_asset import upload_asset, upload_many_assets


def _add_tags(file_id: str, tags: list[Tag]):
    response = requests.post(
        f"{FILES_ENDPOINT}/{file_id}/tags",
        json=AddTagsRequest(tags=tags).model_dump(),
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def _add_tags_by_query(set_tag_request: AddTagsByQueryRequest):
    response = requests.post(
        f"{TAGS_ENDPOINT}",
        json=set_tag_request.model_dump(),
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def _remove_tags_by_query(remove_tag_request: RemoveTagsByQueryRequest):
    response = requests.post(
        f"{TAGS_ENDPOINT}/remove",
        json=remove_tag_request.model_dump(),
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def _delete_tag(file_id: str, tag: Tag):
    response = requests.delete(
        f"{FILES_ENDPOINT}/{file_id}/tags/{tag}", timeout=REQUEST_TIMEOUT
    )
    response.raise_for_status()


def _get_all_tags() -> AllTags:
    response = requests.get(f"{TAGS_ENDPOINT}", timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return AllTags(tag for tag in response.json())


def _delete_tags(tag_to_delete: str):
    response = requests.delete(
        f"{TAGS_ENDPOINT}/{tag_to_delete}",
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()


def test_indexing_does_not_add_tags():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")

    assert not file.tags


def test_add_tag():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")

    tag = "test_tag"

    _add_tags(str(file.file_id), [tag])

    get_file_preview_by_name(
        "basic_email.eml", wait_for_celery_idle=True, checker=lambda f: f.tags == [tag]
    )


def test_add_tag_by_query():
    tag = "test"
    assets = ["basic_email.eml", "text.txt"]

    upload_many_assets(assets)
    fetch_files_from_api("*", expected_no_of_files=len(assets))

    set_tag_request = AddTagsByQueryRequest(
        tags=[tag],
        query=QueryParameters(search_string="*", query_id=fetch_query_id()),
    )
    _add_tags_by_query(set_tag_request)

    fetch_files_from_api(
        "*", expected_no_of_files=len(assets), wait_for_celery_idle=True
    )

    for file in assets:
        get_file_preview_by_name(file, checker=lambda f: tag in (f.tags or []))


def test_add_tags_by_query():
    tags = ["test", "test-1", "testö3!"]
    assets = ["basic_email.eml", "text.txt"]

    upload_many_assets(assets)
    fetch_files_from_api("*", expected_no_of_files=len(assets))

    set_tag_request = AddTagsByQueryRequest(
        tags=tags, query=QueryParameters(search_string="*", query_id=fetch_query_id())
    )
    _add_tags_by_query(set_tag_request)

    fetch_files_from_api(
        "*", expected_no_of_files=len(assets), wait_for_celery_idle=True
    )

    for file in assets:
        get_file_preview_by_name(
            file, checker=lambda f: all(t in (f.tags or []) for t in tags)
        )


def test_delete_tag():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")
    file_id = str(file.file_id)
    keep_tag = "keep_tag"
    wrong_tag = "wrong_tag"

    _add_tags(file_id, [keep_tag, wrong_tag])
    get_file_preview_by_name(
        "basic_email.eml",
        wait_for_celery_idle=True,
        checker=lambda f: len(f.tags or []) == 2,
    )

    _delete_tag(file_id, wrong_tag)
    get_file_preview_by_name(
        "basic_email.eml",
        wait_for_celery_idle=True,
        checker=lambda f: f.tags == [keep_tag],
    )

    _delete_tag(file_id, keep_tag)
    get_file_preview_by_name(
        "basic_email.eml", wait_for_celery_idle=True, checker=lambda f: not f.tags
    )

    _add_tags(file_id, [keep_tag])
    get_file_preview_by_name(
        "basic_email.eml",
        wait_for_celery_idle=True,
        checker=lambda f: f.tags == [keep_tag],
    )


def test_delete_tags():
    tag = "test"
    assets = ["basic_email.eml", "text.txt"]

    upload_many_assets(assets)
    fetch_files_from_api("*", expected_no_of_files=len(assets))

    set_tag_request = AddTagsByQueryRequest(
        tags=[tag],
        query=QueryParameters(search_string="*", query_id=fetch_query_id()),
    )
    _add_tags_by_query(set_tag_request)

    fetch_files_from_api(
        "tags:test", expected_no_of_files=len(assets), wait_for_celery_idle=True
    )

    _delete_tags(tag)

    fetch_files_from_api(
        "*", expected_no_of_files=len(assets), wait_for_celery_idle=True
    )

    for file in assets:
        get_file_preview_by_name(file, checker=lambda f: tag not in (f.tags or []))


def test_remove_tags_by_query_spares_the_files_the_query_misses():
    """The point of the query-scoped removal: unlike deleting a tag, it takes the tag
    off the matched files and leaves it on every other file that carries it."""
    # One tag stays put; the other was applied too widely and is being narrowed.
    keep_tag = "keep_tag"
    too_wide = "urgent"
    narrowed, spared = "basic_email.eml", "text.txt"
    assets = [narrowed, spared]

    upload_many_assets(assets)
    fetch_files_from_api("*", expected_no_of_files=len(assets))

    _add_tags_by_query(
        AddTagsByQueryRequest(
            tags=[keep_tag, too_wide],
            query=QueryParameters(search_string="*", query_id=fetch_query_id()),
        )
    )
    for file in assets:
        get_file_preview_by_name(
            file,
            wait_for_celery_idle=True,
            checker=lambda f: set(f.tags or []) == {keep_tag, too_wide},
        )

    _remove_tags_by_query(
        RemoveTagsByQueryRequest(
            tags=[too_wide],
            query=QueryParameters(
                search_string=f"filename:{narrowed}", query_id=fetch_query_id()
            ),
        )
    )

    get_file_preview_by_name(
        narrowed, wait_for_celery_idle=True, checker=lambda f: f.tags == [keep_tag]
    )
    # A tag that is still there satisfies its checker on the first poll, so this
    # needs a barrier of its own: celery idle proves the fan-out has drained, and an
    # over-matching query would therefore already have stripped `spared` too.
    get_file_preview_by_name(
        spared,
        wait_for_celery_idle=True,
        checker=lambda f: set(f.tags or []) == {keep_tag, too_wide},
    )


def test_remove_tags_by_query_ignores_a_tag_no_match_carries():
    """Removing a tag a file does not carry is a no-op, so the tags it does carry are
    still there afterwards."""
    tag = "test"
    asset = "basic_email.eml"

    upload_asset(asset)
    fetch_files_from_api("*", expected_no_of_files=1)

    _add_tags_by_query(
        AddTagsByQueryRequest(
            tags=[tag],
            query=QueryParameters(search_string="*", query_id=fetch_query_id()),
        )
    )
    get_file_preview_by_name(
        asset, wait_for_celery_idle=True, checker=lambda f: f.tags == [tag]
    )

    # Only the tag nothing carries: a removal that raises on the absent tag leaves
    # the file as it was, which asserting on the emptied list could not tell apart.
    _remove_tags_by_query(
        RemoveTagsByQueryRequest(
            tags=["never_applied"],
            query=QueryParameters(search_string="*", query_id=fetch_query_id()),
        )
    )

    get_file_preview_by_name(
        asset, wait_for_celery_idle=True, checker=lambda f: f.tags == [tag]
    )


def test_add_tag_is_idempotent():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")
    file_id = str(file.file_id)

    tag = "test_tag"

    _add_tags(file_id, [tag])
    get_file_preview_by_name(
        "basic_email.eml", wait_for_celery_idle=True, checker=lambda f: f.tags == [tag]
    )

    _add_tags(file_id, [tag])
    get_file_preview_by_name(
        "basic_email.eml", wait_for_celery_idle=True, checker=lambda f: f.tags == [tag]
    )


def test_all_tags():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")

    tag = "test_tag"

    _add_tags(str(file.file_id), [tag])

    fetch_files_from_api(wait_for_celery_idle=True)

    all_tags = _get_all_tags()
    assert all_tags == [tag]


def test_all_tags_with_multiple_tags():
    upload_asset("basic_email.eml")
    file = get_file_preview_by_name("basic_email.eml")

    tag1 = "test_tag1"
    tag2 = "test_tag2"

    _add_tags(str(file.file_id), [tag1, tag2])

    fetch_files_from_api(wait_for_celery_idle=True)

    all_tags = _get_all_tags()
    assert all_tags == [tag1, tag2]


def test_all_tags_with_multiple_files_and_multiple_tags():
    upload_asset("basic_email.eml")
    file1 = get_file_preview_by_name("basic_email.eml")

    tag1 = "test_tag1"

    _add_tags(str(file1.file_id), [tag1])

    upload_asset("text.txt")
    file2 = get_file_preview_by_name("text.txt")
    tag2 = "test_tag2"

    _add_tags(str(file2.file_id), [tag2])

    fetch_files_from_api(expected_no_of_files=2, wait_for_celery_idle=True)

    all_tags = _get_all_tags()

    assert len(all_tags) == 2
    assert tag1 in all_tags
    assert tag2 in all_tags


def test_many_separate_tag_additions_do_not_overwrite():
    """Regression test: verify that many separate _add_tags calls don't
    race/overwrite."""
    upload_asset("empty_file.txt")
    file = get_file_preview_by_name("empty_file.txt")
    file_id = str(file.file_id)

    num_tags = 100
    expected_tags = [f"tag_{i}" for i in range(num_tags)]

    for tag in expected_tags:
        _add_tags(file_id, [tag])

    get_file_preview_by_name(
        "empty_file.txt",
        wait_for_celery_idle=True,
        checker=lambda f: set(f.tags or []) == set(expected_tags),
    )
