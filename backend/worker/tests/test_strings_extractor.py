from io import BytesIO
from pathlib import Path

import pytest

from worker.index_file.extractor.strings_extractor import (
    STRINGS_EXTRACTOR_CHUNK_SIZE_BYTES,
    StringsExtractor,
)

TEST_ASSETS_DIR = Path(__file__).parent / "assets"


def _run_strings_extractor(data: bytes) -> bytes:
    """Run StringsExtractor on bytes and return the output bytes."""
    out_content = BytesIO()
    StringsExtractor().extract_file(BytesIO(data), "", "", out_content)
    return out_content.getvalue()


def test_strings_extractor_binary_asset():
    """Check that binary assets do not emit replacement characters."""
    data = (TEST_ASSETS_DIR / "python.png").read_bytes()
    output = _run_strings_extractor(data)

    assert "\ufffd" not in output.decode("utf-8")
    assert len(output) <= len(data)


@pytest.mark.parametrize(
    "raw_input,expected_output",
    [
        (b"\x00abcdef\x00", b"abcdef\n"),
        (b"\x00abcde\x00", b""),
        (b"abcdef", b"abcdef\n"),
        (b"", b""),
    ],
)
def test_strings_extractor_thresholds(raw_input: bytes, expected_output: bytes):
    """Check minimum length, empty input, and final flush behavior."""
    assert _run_strings_extractor(raw_input) == expected_output


def test_strings_extractor_utf16():
    """Check that UTF-16 input extracts readable text."""
    data = "Hello world".encode("utf-16")
    assert _run_strings_extractor(data) == b"Hello world\n"


def test_strings_extractor_chunk_boundary_utf8():
    """Check multi-byte UTF-8 characters crossing the chunk boundary."""
    prefix = b"a" * (STRINGS_EXTRACTOR_CHUNK_SIZE_BYTES - 1)
    data = prefix + ("é" * 20_000).encode("utf-8")
    output = _run_strings_extractor(data)

    assert "\ufffd" not in output.decode("utf-8")


@pytest.mark.limit_memory("50 MB")
def test_strings_extractor_memory_usage(tmp_path: Path):
    """Check memory usage on a large single-line printable file."""
    input_path = tmp_path / "large_line.txt"
    output_path = tmp_path / "out.txt"
    input_path.write_bytes(b"a" * (20 * 1024 * 1024))

    with (
        input_path.open("rb") as in_file,
        output_path.open("wb") as out_content,
    ):
        StringsExtractor().extract_file(in_file, "", "", out_content)

    assert output_path.stat().st_size > 0
