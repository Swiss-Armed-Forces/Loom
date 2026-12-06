from typing import Generator, get_args

import pytest
from requests import HTTPError, RequestException, Response

from worker.services.tika_service import (
    TIKA_ERROR_BODY_MAX_SIZE,
    TikaPermanentError,
    TikaTransientError,
    classify_tika_http_error,
    ocr_languages_for,
)
from worker.settings import TikaAllowedOcrLanguage, TikaCommonOcrLanguage

# A tika stack trace, with the line that classifies it where java puts it: at the end.
OUT_OF_SPACE_BODY = b"""org.apache.tika.exception.TikaException: Unable to extract PDF content
\tat org.apache.tika.parser.pdf.PDFParser.parse(PDFParser.java:231)
Caused by: java.io.IOException: No space left on device
"""

# The other 422: the parse threw over the document rather than over the filesystem.
REFUSED_BODY = b"""org.apache.tika.exception.ZeroByteFileException: no bytes
\tat org.apache.tika.parser.image.ImageParser.parse(ImageParser.java:118)
"""

_FRAME = b"\tat org.apache.tika.parser.pdf.PDFParser.parse(PDFParser.java:231)\n"

# A trace long enough for `TIKA_ERROR_BODY_MAX_SIZE` to cut it, with the cut falling
# between the two bytes of a character so that what is read is not valid UTF-8. The
# `Caused by:` that classifies it sits ahead of the ceiling.
TRUNCATED_BODY = (
    (OUT_OF_SPACE_BODY + _FRAME * (TIKA_ERROR_BODY_MAX_SIZE // len(_FRAME)))[
        : TIKA_ERROR_BODY_MAX_SIZE - 1
    ]
    + "é".encode()
    + _FRAME
)

SPOOL_EXCEEDED_BODY = b"""org.apache.cxf.interceptor.Fault
\tat org.apache.cxf.io.CachedOutputStream.enforceLimits(CachedOutputStream.java:243)
Caused by: org.apache.cxf.io.CacheSizeExceededException
"""


class ChunkedRaw:
    """The half of urllib3's response that `iter_content` dispatches on.

    `Response.iter_content` takes the streaming branch only when `raw` has a `.stream`
    attribute, and that branch yields one HTTP chunk per iteration however large a
    `chunk_size` it was given. A `BytesIO` has no `.stream`, so a fake built on one
    takes the file-like branch instead, where a single read returns the whole body - and
    a classifier that reads one chunk then passes a test it would fail in production.
    """

    def __init__(self, body: bytes, chunk_size: int = 16):
        self._chunks = [
            body[at : at + chunk_size] for at in range(0, len(body), chunk_size)
        ]

    def stream(self, _amt: int, **_kwargs: object) -> Generator[bytes, None, None]:
        yield from self._chunks

    def close(self) -> None:
        """Called by `Response.close`, which the classifier uses to free the socket."""


class UnreadableRaw(ChunkedRaw):
    """A body the transport gives up on part way through."""

    def stream(self, _amt: int, **_kwargs: object) -> Generator[bytes, None, None]:
        yield self._chunks[0]
        raise RequestException("connection reset while reading the error body")


def _http_error(status_code: int | None, raw: ChunkedRaw | None = None) -> HTTPError:
    if status_code is None:
        return HTTPError("no response")
    response = Response()
    response.status_code = status_code
    response.raw = raw
    return HTTPError(f"HTTP {status_code}", response=response)


@pytest.mark.parametrize(
    "status_code",
    [500, 502, 503, 504, 429, 408, 301],
)
def test_server_side_statuses_are_transient(status_code: int):
    """A tika that is unwell has to be asked again, not routed around.

    503 in particular is what a saturated fork pool answers, and treating it as a
    property of the document sends PDFs to the strings extractor.
    """
    assert isinstance(
        classify_tika_http_error(_http_error(status_code)), TikaTransientError
    )


@pytest.mark.parametrize("status_code", [400, 405, 415, 422])
def test_refusals_are_permanent(status_code: int):
    """Tika refusing the document itself is reproducible, so retrying only costs
    time."""
    assert isinstance(
        classify_tika_http_error(_http_error(status_code)), TikaPermanentError
    )


def test_a_full_filesystem_is_transient():
    """A parse that could not get a temp file is tika being unwell, not a refusal.

    It arrives wearing 422, a refusal's status, because tika reports the parser's own
    exception - and taking it at face value loses every file crossing the pipeline
    while /tmp is full, each to a fallback extractor it is never retried out of.
    """
    error = _http_error(422, ChunkedRaw(OUT_OF_SPACE_BODY))

    assert isinstance(classify_tika_http_error(error), TikaTransientError)


def test_a_body_too_large_to_spool_is_permanent():
    """The spool ceiling is reached by the same upload every time.

    CXF raises past `CachedOutputStream.MaxSize` as a RuntimeException, so it arrives as
    a 5xx, where retrying re-uploads the document to the same ceiling for the whole
    backoff budget before degrading to where it was always going.
    """
    error = _http_error(500, ChunkedRaw(SPOOL_EXCEEDED_BODY))

    assert isinstance(classify_tika_http_error(error), TikaPermanentError)


def test_two_refusals_do_not_read_the_same():
    """A 422 stands for every way a parse can throw, so the status cannot be the
    message.

    A full /tmp, a document tika will not take and a parser falling over on an endpoint
    it does not get on with all arrive under it. Logging the status alone is what let a
    parse failure be read as a scratch-space failure and chased as the wrong bug.
    """
    refused = classify_tika_http_error(_http_error(422, ChunkedRaw(REFUSED_BODY)))
    no_space = classify_tika_http_error(_http_error(422, ChunkedRaw(OUT_OF_SPACE_BODY)))

    assert "ZeroByteFileException" in str(refused)
    assert "No space left on device" in str(no_space)
    assert str(refused) != str(no_space)


def test_a_refusal_with_no_body_says_only_what_it_knows():
    """Tika sends a bare 422 unless `returnStackTrace` is on.

    The message then carries no reason, rather than inventing one - and its absence is
    the sign that the server answering is not configured by this chart.
    """
    error = classify_tika_http_error(_http_error(422, ChunkedRaw(b"")))

    assert str(error) == "tika refused the document: HTTP 422"


def test_an_unreadable_body_classifies_on_the_status():
    """A body that cannot be read is no evidence, and must not become an exception.

    `classify_tika_http_error` is what the caller reaches for to turn a failure into a
    verdict; raising a second, unrelated failure out of it crashes the task instead.
    """
    error = _http_error(422, UnreadableRaw(OUT_OF_SPACE_BODY))

    assert isinstance(classify_tika_http_error(error), TikaPermanentError)


def test_a_body_cut_by_the_ceiling_still_classifies():
    """Stopping at the ceiling leaves a partial character, which is not valid UTF-8.

    Refusing to decode that drops the body, and with it the `No space left on device`
    that is the one thing separating a full /tmp from a document tika will not take.
    """
    error = _http_error(422, ChunkedRaw(TRUNCATED_BODY))

    assert isinstance(classify_tika_http_error(error), TikaTransientError)


def test_missing_response_is_transient():
    """An HTTPError with no response carries no evidence of a permanent refusal."""
    assert isinstance(classify_tika_http_error(_http_error(None)), TikaTransientError)


def test_the_options_offered_are_languages_tesseract_has():
    """`ocr_languages_for` appends the guess straight into `X-Tika-OCRLanguage`, so an
    option that is not a tesseract code is an invalid header at runtime, per file."""
    offered = {member.value for member in TikaCommonOcrLanguage}
    assert offered - {TikaCommonOcrLanguage.OTHER.value} <= set(
        get_args(TikaAllowedOcrLanguage)
    )


@pytest.mark.parametrize(
    "inferred, expected",
    [
        # Appended to the configured set, not substituted for it.
        (TikaCommonOcrLanguage.SPA, ["eng", "deu", "fra", "spa"]),
        # Already configured, so the header must not carry it twice: tesseract reads
        # `eng+deu+fra+deu` as a repeated pass over the same traineddata.
        (TikaCommonOcrLanguage.DEU, ["eng", "deu", "fra"]),
        (None, ["eng", "deu", "fra"]),
    ],
)
def test_the_inferred_language_is_appended_once(
    inferred: TikaCommonOcrLanguage | None, expected: list[str]
):
    assert ocr_languages_for(inferred) == expected
