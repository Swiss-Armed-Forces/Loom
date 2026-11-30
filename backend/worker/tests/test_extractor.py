from contextlib import contextmanager
from gzip import open as gzip_open
from lzma import FILTER_LZMA2
from lzma import open as xz_open
from os import walk
from pathlib import Path
from tarfile import open as tar_open
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile
from typing import IO, Callable, ContextManager, Iterator
from zipfile import ZipFile

import pytest
from common.services.lazybytes_service import InMemoryTempLazyBytesService
from common.utils.random_file import random_file
from pydantic import BaseModel
from zstandard import ZstdCompressionParameters, ZstdCompressor

from worker.index_file.extractor.base import (
    ExtractNotSupported,
    ExtractorBase,
    NamedFileExtractorBase,
)
from worker.index_file.extractor.gzip_extractor import (
    GZIP_EXTRACTOR_READ_CHUNK_SIZE_BYTES,
    GzipExtractor,
)
from worker.index_file.extractor.pcap_extractor import (
    PcapExtractor,
    export_object_protocols,
)
from worker.index_file.extractor.pst_extractor import (
    PstExtractor,
)
from worker.index_file.extractor.tar_extractor import TarExtractor
from worker.index_file.extractor.unar_extractor import UnarExtractor
from worker.index_file.extractor.xz_extractor import (
    XZ_EXTRACTOR_READ_CHUNK_SIZE_BYTES,
    XZExtractor,
)
from worker.index_file.extractor.zip_extractor import ZipExtractor
from worker.index_file.extractor.zstd_extractor import (
    ZSTD_EXTRACTOR_READ_CHUNK_SIZE_BYTES,
    ZstdExtractor,
)

TEST_ASSETS_DIR = Path(__file__).parent / "assets"
GB = 1024**3


class ExpectedDirectoryStructure(BaseModel):
    """Pydantic model for expected directory structure."""

    files: list[Path] = []
    dirs: list[Path] = []


def assert_directory_structure(
    base_path: Path, expected: ExpectedDirectoryStructure
) -> None:
    """Assert that a directory matches the expected structure.

    Args:
        base_path: Path to the directory to check
        expected: ExpectedDirectoryStructure containing expected files and directories

    Raises:
        AssertionError: If the directory structure doesn't match expectations
    """
    all_items: list[Path] = list(base_path.rglob("*"))
    all_files: list[Path] = [p for p in all_items if p.is_file()]
    all_dirs: list[Path] = [p for p in all_items if p.is_dir()]

    relative_files: list[Path] = [p.relative_to(base_path) for p in all_files]
    relative_dirs: list[Path] = [p.relative_to(base_path) for p in all_dirs]

    assert set(relative_files) == set(
        expected.files
    ), f"Files mismatch. Expected: {expected.files}, Got: {relative_files}"
    assert set(relative_dirs) == set(
        expected.dirs
    ), f"Directories mismatch. Expected: {expected.dirs}, Got: {relative_dirs}"


def count_files(directory: str) -> int:
    """Count total number of files in a directory recursively."""
    return sum(len(filenames) for _, _, filenames in walk(directory))


@pytest.mark.parametrize(
    "extractor_class,unsupported_file,file_type",
    [
        (PstExtractor, "evil.zip", "application/zip"),
        (PcapExtractor, "evil.zip", "application/zip"),
        (TarExtractor, "pdf-annotated.pdf", "application/pdf"),
        (TarExtractor, "testarchive.zip", "application/zip"),
        (TarExtractor, "testiso.iso", "application/x-iso9660-image"),
        (ZipExtractor, "empty_file.tar.gz", "application/x-tar"),
        (UnarExtractor, "pdf-annotated.pdf", "application/pdf"),
        (UnarExtractor, "basic_email.eml", "message/rfc822"),
    ],
)
def test_extractor_unsupported(
    extractor_class: type[ExtractorBase],
    unsupported_file: str,
    file_type: str,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    """Test that extractors raise ExtractNotSupported for unsupported files."""
    processor = extractor_class()
    filepath = TEST_ASSETS_DIR / unsupported_file

    with (
        filepath.open("rb") as f,
        TemporaryDirectory() as d,
        NamedTemporaryFile() as out_content,
    ):
        lazy_bytes = lazybytes_service_inmemory.from_file(f)
        with pytest.raises(ExtractNotSupported):
            processor.extract(lazy_bytes, file_type, d, out_content)


# pylint: disable=too-many-arguments,too-many-positional-arguments
@pytest.mark.parametrize(
    "extractor_class,test_file,file_type,file_count,has_stdout,expected_structure",
    [
        (
            PstExtractor,
            "testarchive.pst",
            "application/vnd.ms-outlook",
            1,
            False,
            None,
        ),
        (
            PcapExtractor,
            "http.pcap",
            "application/vnd.tcpdump.pcap",
            None,
            True,
            None,
        ),
        # An exported object keeps the name its dissector gave it, under a
        # directory named after that dissector.
        (
            PcapExtractor,
            "http_object.pcap",
            "application/vnd.tcpdump.pcap",
            1,
            True,
            ExpectedDirectoryStructure(
                files=[Path("http/index.html")],
                dirs=[Path(protocol) for protocol in export_object_protocols()],
            ),
        ),
        (TarExtractor, "empty_file.tar", "application/x-tar", 1, False, None),
        (TarExtractor, "empty_file.tar.gz", "application/x-tar", 1, False, None),
        (TarExtractor, "hidden_file.tar", "application/x-tar", 1, False, None),
        (TarExtractor, "hidden_file.tar.gz", "application/x-tar", 1, False, None),
        (TarExtractor, "multi_file.tar", "application/x-tar", 3, False, None),
        (TarExtractor, "multi_file.tar.gz", "application/x-tar", 3, False, None),
        (TarExtractor, "sub_folder.tar", "application/x-tar", 2, False, None),
        (TarExtractor, "sub_folder.tar.gz", "application/x-tar", 2, False, None),
        (
            TarExtractor,
            "sub_sub_folder.tar",
            "application/x-tar",
            3,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path(
                        "sub_sub_folder_top_tar/sub_sub_folder_bot_tar/child_file_tar"
                    ),
                    Path("sub_sub_folder_top_tar/middle_file_tar"),
                    Path("super_parent_file_tar"),
                ],
                dirs=[
                    Path("sub_sub_folder_top_tar"),
                    Path("sub_sub_folder_top_tar/sub_sub_folder_bot_tar"),
                ],
            ),
        ),
        (TarExtractor, "sub_sub_folder.tar.gz", "application/x-tar", 3, False, None),
        # RAR4 and RAR5 are different container formats; tika parses the first
        # and refuses the second, so both have to be read here.
        (
            UnarExtractor,
            "testarchive_rar4.rar",
            "application/vnd.rar",
            3,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path("testarchive/emptyfile.ignore"),
                    Path("testarchive/testfile01.txt"),
                    Path("testarchive/testfile02.txt"),
                ],
                dirs=[Path("testarchive")],
            ),
        ),
        (
            UnarExtractor,
            "testarchive_rar5.rar",
            "application/vnd.rar",
            3,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path("testarchive/emptyfile.ignore"),
                    Path("testarchive/testfile01.txt"),
                    Path("testarchive/testfile02.txt"),
                ],
                dirs=[Path("testarchive")],
            ),
        ),
        (
            UnarExtractor,
            "testarchive_larger.rar",
            "application/vnd.rar",
            6,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path("morestuff/onemore/pdf-annotated.tex"),
                    Path("morestuff/onemore/python.png"),
                    Path("morestuff/home.pdf"),
                    Path("testarchive/emptyfile.ignore"),
                    Path("testarchive/testfile01.txt"),
                    Path("testarchive/testfile02.txt"),
                ],
                dirs=[
                    Path("morestuff"),
                    Path("morestuff/onemore"),
                    Path("testarchive"),
                ],
            ),
        ),
        # tika reads most 7z through commons-compress, but answers 422 for a
        # PPMd-compressed one, so that is the 7z that reaches this extractor.
        (
            UnarExtractor,
            "testarchive_ppmd.7z",
            "application/x-7z-compressed",
            3,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path("testarchive/emptyfile.ignore"),
                    Path("testarchive/testfile01.txt"),
                    Path("testarchive/testfile02.txt"),
                ],
                dirs=[Path("testarchive")],
            ),
        ),
        (ZipExtractor, "archive.zip", "application/zip", 1, False, None),
        (ZipExtractor, "testarchive.zip", "application/zip", 3, False, None),
        (
            ZipExtractor,
            "testarchive_larger.zip",
            "application/zip",
            6,
            False,
            ExpectedDirectoryStructure(
                files=[
                    Path("morestuff/onemore/pdf-annotated.tex"),
                    Path("morestuff/onemore/python.png"),
                    Path("morestuff/home.pdf"),
                    Path("testarchive/emptyfile.ignore"),
                    Path("testarchive/testfile01.txt"),
                    Path("testarchive/testfile02.txt"),
                ],
                dirs=[
                    Path("morestuff"),
                    Path("morestuff/onemore"),
                    Path("testarchive"),
                ],
            ),
        ),
        (
            ZstdExtractor,
            "empty_file.tar.zst",
            "application/zstd",
            1,
            False,
            ExpectedDirectoryStructure(
                files=[Path("0")],
                dirs=[],
            ),
        ),
        (
            XZExtractor,
            "empty_file.tar.xz",
            "application/x-xz",
            1,
            False,
            ExpectedDirectoryStructure(
                files=[Path("0")],
                dirs=[],
            ),
        ),
        (
            GzipExtractor,
            "empty_file.tar.gz",
            "application/gzip",
            1,
            False,
            ExpectedDirectoryStructure(
                files=[Path("0")],
                dirs=[],
            ),
        ),
    ],
)
def test_extractor_extraction(
    extractor_class: type[ExtractorBase],
    test_file: str,
    file_type: str,
    file_count: int | None,
    has_stdout: bool,
    expected_structure: ExpectedDirectoryStructure | None,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    """Test that extractors correctly extract supported files."""
    processor = extractor_class()
    filepath = TEST_ASSETS_DIR / test_file

    with (
        filepath.open("rb") as f,
        TemporaryDirectory() as d,
        NamedTemporaryFile() as out_content,
    ):
        lazy_bytes = lazybytes_service_inmemory.from_file(f)
        processor.extract(lazy_bytes, file_type, d, out_content)

        if file_count is not None:
            assert count_files(d) == file_count

        if has_stdout:
            out_content.seek(0)
            assert len(out_content.read()) > 0

        if expected_structure is not None:
            assert_directory_structure(Path(d), expected_structure)


# Type alias for archive factory functions
ArchiveFactory = Callable[[Path, int], ContextManager[IO]]


@contextmanager
def create_tar_test_archive(tmp_path: Path, random_file_size: int) -> Iterator[IO]:
    """Create a tar archive with a large random file for memory testing."""
    with TemporaryFile(dir=tmp_path) as tar_file:
        with tar_open(fileobj=tar_file, mode="w") as archive:
            with random_file(tmp_path, random_file_size) as fd:
                tarinfo = archive.gettarinfo(arcname="random_file", fileobj=fd)
                archive.addfile(tarinfo, fd)
        tar_file.flush()
        tar_file.seek(0)
        yield tar_file


@contextmanager
def create_zip_test_archive(tmp_path: Path, random_file_size: int) -> Iterator[IO]:
    """Create a zip archive with a large random file for memory testing."""
    with TemporaryFile(dir=tmp_path) as zip_file:
        with ZipFile(zip_file, "w") as archive:
            with random_file(tmp_path, random_file_size) as fd:
                archive.write(fd.name, "random_file")
        zip_file.flush()
        zip_file.seek(0)
        yield zip_file


@contextmanager
def create_zstd_test_archive(tmp_path: Path, random_file_size: int) -> Iterator[IO]:
    """Create a zstd-compressed file with large random data for memory testing."""
    with NamedTemporaryFile(dir=tmp_path) as zstd_file:
        # window_log controls window size: 2^window_log bytes
        # window_log=15 = 32 KiB, window_log=17 = 128 KiB, window_log=20 = 1 MiB
        cctx = ZstdCompressor(
            compression_params=ZstdCompressionParameters(window_log=15)
        )
        with random_file(tmp_path, random_file_size) as fd:
            with cctx.stream_writer(zstd_file, closefd=False) as compressor:
                while chunk := fd.read(ZSTD_EXTRACTOR_READ_CHUNK_SIZE_BYTES):
                    compressor.write(chunk)
        zstd_file.flush()
        zstd_file.seek(0)
        yield zstd_file


@contextmanager
def create_gz_test_archive(tmp_path: Path, random_file_size: int) -> Iterator[IO]:

    with NamedTemporaryFile(dir=tmp_path, suffix=".gz") as gz_file:
        with (
            gzip_open(gz_file, "wb", compresslevel=1) as compressor,
            random_file(tmp_path, random_file_size) as fd,
        ):
            while chunk := fd.read(GZIP_EXTRACTOR_READ_CHUNK_SIZE_BYTES):
                compressor.write(chunk)
        gz_file.flush()
        gz_file.seek(0)
        yield gz_file


@contextmanager
def create_xz_test_archive(tmp_path: Path, random_file_size: int) -> Iterator[IO]:
    # Those are the minimum allowed filters so it takes the least amount of
    # resource when decompressing
    minimum_filters = [
        {
            "id": FILTER_LZMA2,
            "dict_size": 4096,  # The minimum 4 KiB
        }
    ]

    with NamedTemporaryFile(dir=tmp_path, suffix=".xz") as xz_file:
        with (
            xz_open(xz_file, "wb", filters=minimum_filters) as compressor,
            random_file(tmp_path, random_file_size) as fd,
        ):
            while chunk := fd.read(XZ_EXTRACTOR_READ_CHUNK_SIZE_BYTES):
                compressor.write(chunk)
        xz_file.flush()
        xz_file.seek(0)
        yield xz_file


@pytest.mark.parametrize(
    "extractor_class,archive_factory,file_type,expected_output_file",
    [
        pytest.param(
            TarExtractor,
            create_tar_test_archive,
            "application/x-tar",
            "random_file",
            marks=pytest.mark.limit_memory("2 MB"),
        ),
        pytest.param(
            ZipExtractor,
            create_zip_test_archive,
            "application/zip",
            "random_file",
            marks=pytest.mark.limit_memory("2 MB"),
        ),
        pytest.param(
            ZstdExtractor,
            create_zstd_test_archive,
            "application/zstd",
            "0",
            marks=pytest.mark.limit_memory("4 MB"),
        ),
        pytest.param(
            XZExtractor,
            create_xz_test_archive,
            "application/x-xz",
            "0",
            marks=pytest.mark.limit_memory("5 MB"),
        ),
        pytest.param(
            GzipExtractor,
            create_gz_test_archive,
            "application/gzip",
            "0",
            marks=pytest.mark.limit_memory("4 MB"),
        ),
    ],
)
@pytest.mark.parametrize("random_file_size", [1 * GB, 2 * GB])
def test_extractor_memory_usage(
    extractor_class: type[NamedFileExtractorBase],
    archive_factory: ArchiveFactory,
    file_type: str,
    expected_output_file: str,
    random_file_size: int,
    tmp_path: Path,
):
    """Test that extractors don't consume excessive memory when processing large
    files."""
    with archive_factory(tmp_path, random_file_size) as archive_file:
        with NamedTemporaryFile() as out_content:
            processor = extractor_class()
            processor.extract_file(archive_file, file_type, str(tmp_path), out_content)

        filepath = tmp_path / expected_output_file
        assert filepath.is_file()
        assert filepath.stat().st_size != 0
