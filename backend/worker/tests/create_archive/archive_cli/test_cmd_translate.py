from pathlib import Path

from common.file.file_repository import TranslatedLanguage
from common.services.lazybytes_service import InMemoryFileStorageLazyBytesService
from create_archive.archive_cli.helpers import _make_entry, _run
from create_archive.archive_helpers import ArchiveEntry, build_archive


def _entry_with_translation(name: str, text: str | None) -> ArchiveEntry:
    translation = TranslatedLanguage(text=text) if text is not None else None
    return _make_entry(name, translation=translation)


class TestCliTranslate:
    def test_prints_translation_text(
        self,
        tmp_path: Path,
        file_storage_service_inmemory: InMemoryFileStorageLazyBytesService,
    ) -> None:
        entry = _entry_with_translation("report.pdf", "Hello world")
        archive_dir = build_archive(tmp_path, [entry], file_storage_service_inmemory)

        result = _run(archive_dir, ["translate", "report.pdf"])

        assert result.returncode == 0
        assert result.stdout.strip() == "Hello world"

    def test_no_translation_exits_1(
        self,
        tmp_path: Path,
        file_storage_service_inmemory: InMemoryFileStorageLazyBytesService,
    ) -> None:
        archive_dir = build_archive(
            tmp_path,
            [_entry_with_translation("report.pdf", None)],
            file_storage_service_inmemory,
        )

        result = _run(archive_dir, ["translate", "report.pdf"])

        assert result.returncode == 1
        assert "No translation" in result.stderr

    def test_nonexistent_file_exits_1(
        self,
        tmp_path: Path,
        file_storage_service_inmemory: InMemoryFileStorageLazyBytesService,
    ) -> None:
        archive_dir = build_archive(
            tmp_path,
            [_entry_with_translation("report.pdf", None)],
            file_storage_service_inmemory,
        )

        result = _run(archive_dir, ["translate", "does_not_exist.pdf"])

        assert result.returncode == 1

    def test_ambiguous_name_exits_1(
        self,
        tmp_path: Path,
        file_storage_service_inmemory: InMemoryFileStorageLazyBytesService,
    ) -> None:
        entries = [
            _entry_with_translation("dir_a/report.pdf", "A"),
            _entry_with_translation("dir_b/report.pdf", "B"),
        ]
        archive_dir = build_archive(tmp_path, entries, file_storage_service_inmemory)

        result = _run(archive_dir, ["translate", "report.pdf"])

        assert result.returncode == 1
        assert "ambiguous" in result.stderr
