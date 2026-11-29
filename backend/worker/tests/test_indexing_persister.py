from common.file.file_repository import File, FilePurePath

from worker.index_file.infra.indexing_persister import _remove_tag


def _file(tags: list[str]) -> File:
    return File(
        full_name=FilePurePath("report.pdf"),
        source="api-upload",
        sha256="abc123",
        size=42,
        tags=tags,
    )


def test_removing_a_tag_a_file_does_not_carry_is_a_no_op():
    """A query-scoped sweep reaches files that carry none of the named tags, and a
    replayed mutation re-runs against a document another worker may already have
    stripped.

    Either raising would abort the whole flush cycle, for every object.
    """
    file = _file(["keep"])

    _remove_tag(file, "never_applied")

    assert file.tags == ["keep"]
