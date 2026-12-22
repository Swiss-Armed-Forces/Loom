from codecs import IncrementalDecoder, getincrementaldecoder
from collections.abc import Iterator
from typing import IO

from chardet import detect

from worker.index_file.extractor.base import NamedFileExtractorBase

STRINGS_EXTRACTOR_SAMPLE_SIZE_BYTES = 8192
STRINGS_EXTRACTOR_CHUNK_SIZE_BYTES = 65536
STRINGS_EXTRACTOR_MINIMAL_SEQUENCE_LENGTH = 6
REPLACEMENT_CHARACTER = "\ufffd"
# `replace` turns every undecodable byte into REPLACEMENT_CHARACTER, which the
# character loop below treats as a break between sequences. A handler that drops the
# byte or spells it out as printable text, such as `ignore` or `backslashreplace`,
# would instead join the two runs on either side of it into one.
STRINGS_EXTRACTOR_DECODE_ERROR_HANDLER = "replace"
STRINGS_EXTRACTOR_MAX_SEQUENCE_LENGTH = 64 * 1024


def _write_sequence_to_out_content_when_valid(
    current_sequence: list[str], out_content: IO[bytes]
) -> list[str]:
    """Write the sequence if it is long enough.

    Return a new empty list.
    """
    if len(current_sequence) >= STRINGS_EXTRACTOR_MINIMAL_SEQUENCE_LENGTH:
        seq = "".join(current_sequence)
        out_content.write(seq.encode())
        out_content.write(b"\n")
    return []


def _decode_file_in_chunks(
    fileobj: IO[bytes], decoder: IncrementalDecoder
) -> Iterator[str]:
    """Decode the file and yield the text one chunk at a time."""
    while True:
        chunk = fileobj.read(STRINGS_EXTRACTOR_CHUNK_SIZE_BYTES)
        if not chunk:
            break
        try:
            text = decoder.decode(chunk)
        except (UnicodeError, AssertionError):
            decoder = getincrementaldecoder("ascii")(
                errors=STRINGS_EXTRACTOR_DECODE_ERROR_HANDLER
            )
            text = decoder.decode(chunk)
        yield text
    # A chunk can end in the middle of a multi-byte character. The decoder
    # holds those bytes, and final=True makes it release them.
    try:
        final_text = decoder.decode(b"", final=True)
    except (UnicodeError, AssertionError):
        final_text = ""
    yield final_text


class StringsExtractor(NamedFileExtractorBase):
    """Extract readable text from a file, similar to the strings tool.

    This is a last-resort fallback for binary files and files that Tika could not
    handle. It guesses the encoding from the start of the file and writes each run of at
    least 6 printable characters on its own line.
    """

    def extract_file(
        self, fileobj: IO[bytes], _: str, __: str, out_content: IO[bytes]
    ) -> None:
        # Guess the encoding from a sample, to avoid loading the whole file.
        raw_data_in_bytes_sample = fileobj.read(STRINGS_EXTRACTOR_SAMPLE_SIZE_BYTES)
        fileobj.seek(0)

        # Detect the encoding from the sample only,
        # so that we do not have to load the entire
        # file into memory. prefer_superset=True gives a broader
        # encoding that can also decode the rest of the file.
        result_of_detected_data = detect(raw_data_in_bytes_sample, prefer_superset=True)

        # We store the detected encoding name as a string. chardet may also
        # return None, so we use "or" to fall back to "ascii".
        # chardet returns None when it cannot guess.
        encoding_as_string = result_of_detected_data["encoding"] or "ascii"

        # chardet may return a valid encoding name that codecs might
        # now know. In that case we fall back to an ASCII decoder.
        try:
            decoder = getincrementaldecoder(encoding_as_string)(
                errors=STRINGS_EXTRACTOR_DECODE_ERROR_HANDLER
            )
        except (LookupError, AssertionError):
            decoder = getincrementaldecoder("ascii")(
                errors=STRINGS_EXTRACTOR_DECODE_ERROR_HANDLER
            )

        # This list will eventually form words and sequences.
        current_sequence = []

        for decoded_text in _decode_file_in_chunks(fileobj, decoder):
            # Because decoded_text is a str, the for-loop walks character by
            # character, so naming the variable "char" makes sense.
            for char in decoded_text:
                char_is_normal_text = (
                    char.isprintable() and char != REPLACEMENT_CHARACTER
                )
                char_is_tab = char == "\t"
                if char_is_normal_text or char_is_tab:
                    current_sequence.append(char)
                    if len(current_sequence) >= STRINGS_EXTRACTOR_MAX_SEQUENCE_LENGTH:
                        # Write the text that is still waiting at the end of the file.
                        current_sequence = _write_sequence_to_out_content_when_valid(
                            current_sequence, out_content
                        )
                else:
                    current_sequence = _write_sequence_to_out_content_when_valid(
                        current_sequence, out_content
                    )

        # If the file ends with printable characters, no non-printable
        # character ever triggered the flush above. We therefore write the
        # final remaining sequence here as a last safety net.
        current_sequence = _write_sequence_to_out_content_when_valid(
            current_sequence, out_content
        )
