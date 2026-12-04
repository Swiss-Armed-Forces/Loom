"""
tika parser proxy on docker image
https://github.com/apache/tika-docker
https://github.com/chrismattmann/tika-python
https://cwiki.apache.org/confluence/display/TIKA/TikaServer
http://blog.marcoreis.net/text-extraction-and-ocr-with-apache-tika/
https://cwiki.apache.org/confluence/display/TIKA/TikaOCR

"""

import csv
import logging
from contextlib import contextmanager
from itertools import chain
from tempfile import TemporaryFile
from typing import Generator, Iterable, Mapping, cast
from zipfile import BadZipFile
from zipfile import Path as ZipPath
from zipfile import ZipFile

import requests
from common.file.file_repository import TikaMeta
from common.services.lazybytes_service import TempLazyBytes, TempLazyBytesService
from pydantic import BaseModel, ConfigDict, Field
from requests import HTTPError, RequestException, Response

from worker.settings import TikaAllowedOcrLanguage, TikaCommonOcrLanguage, settings

TIKA_METADATA_JOIN_CHAR = ","
TIKA_SPOOLED_MAX_SIZE = int(1 * (1024**2))  # 1 MiB
TIKA_UNPACK_MAX_SIZE = int(512 * (1024**2))  # 512 MiB
TIKA_MAX_TEXT_SIZE = int(2 * (1024**2))  # 2 MiB
TIKA_VERIFY_TLS = False

# Status codes on which tika-server reports that it understood the request and
# refused this particular document: an unsupported media type, an encrypted or
# corrupt file, a malformed request. Every attempt fails the same way.
TIKA_PERMANENT_STATUS_CODES = frozenset({400, 405, 415, 422})

# What a parse that could not get a temp file reports. tika-server answers with the
# parser's own exception, so a full /tmp arrives under a permanent status wearing the
# message of a document it refuses - the one failure in that set that every other file
# is about to hit too. `tika.returnStackTrace` in charts/files/tika/tika-config.xml.tpl
# is what puts the message in the body; without it tika sends the status alone.
TIKA_OUT_OF_SPACE_MARKER = "no space left on device"

# What CXF raises when a request body passes
# `org.apache.cxf.io.CachedOutputStream.MaxSize`, which the chart sets from
# tika.tmp.spoolMaxSizeFactor. It leaves the HTTP stack as a RuntimeException and so
# arrives as a 5xx, but an upload too large to spool is a property of the document:
# every retry re-uploads it to the same ceiling.
TIKA_SPOOL_EXCEEDED_MARKER = "cachesizeexceededexception"

# The body is a stack trace, and the line that classifies it is the `Caused by:` at the
# end. Read to this ceiling rather than in full: nothing past it changes the answer.
TIKA_ERROR_BODY_MAX_SIZE = int(64 * 1024)  # 64 KiB
TIKA_ERROR_BODY_CHUNK_SIZE = int(8 * 1024)  # 8 KiB
# One java exception line, which a log reader is going to see per failed document.
TIKA_REASON_MAX_LENGTH = 300

logger = logging.getLogger(__name__)


class TikaAttachment(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    data: TempLazyBytes


class TikaResult(BaseModel):
    """Tika Parser result."""

    text: TempLazyBytes | None = None
    text_truncated: bool = False
    meta: TikaMeta = Field(default_factory=TikaMeta)
    attachments: list[TikaAttachment] = []


class TikaError(Exception):
    """Tika Parser exception."""


class TikaTransientError(TikaError):
    """Tika failed in a way a later attempt may survive.

    A saturated fork pool, a full /tmp, a parser JVM killed by the task timeout: the
    document is fine, the server was not. Only this type belongs in a task's
    ``autoretry_for``.
    """


class TikaPermanentError(TikaError):
    """Tika understood the request and refused this document.

    Encrypted, corrupt, or of an unsupported media type. Retrying costs a full backoff
    budget and ends in the same place, so callers degrade on the first attempt.
    """


def _error_body(response: Response | None) -> str:
    """Tika's error body, read no further than the ceiling.

    Accumulated rather than taken a chunk at a time: ``chunk_size`` is a ceiling and
    never a floor, so on the streamed ``/unpack/all`` path one iteration is one HTTP
    chunk. The line that classifies a stack trace is the ``Caused by:`` at its end, so
    stopping at the first chunk reads past nothing and decides on the preamble.

    Returns an empty string when the body cannot be read, which classifies on the
    status alone.
    """
    if response is None or response.raw is None:
        return ""
    head = bytearray()
    try:
        for chunk in response.iter_content(TIKA_ERROR_BODY_CHUNK_SIZE):
            head += chunk
            if len(head) >= TIKA_ERROR_BODY_MAX_SIZE:
                break
    except (RequestException, AttributeError, ValueError):
        # Nothing read is no evidence either way, and the status on its own already
        # classifies - but this is the branch that sends a full /tmp back down the
        # permanent path, so it does not pass unrecorded.
        logger.warning("could not read tika's error body", exc_info=True)
        return ""
    finally:
        # Only part of the body was read, so urllib3 holds the connection out of the
        # pool until the HTTPError carrying this response is collected. A 4xx storm is
        # exactly the full-/tmp case, and is no time to be leaking sockets.
        response.close()
    return head.decode("utf-8", errors="replace")


def _reason(body: str) -> str:
    """The one line of tika's error body worth carrying into a task's log.

    A 422 is a generic "the parse threw" wrapper: a full /tmp, a parser that refuses the
    document and a parser that fell over on an endpoint it does not get on with all
    arrive under it, and the status alone makes them the same failure. The first line of
    the trace names what was thrown and a ``Caused by:`` names what threw underneath it;
    the frames between them say only where.

    Empty when tika sent no body, which is itself worth seeing: a 422 carries one only
    where ``returnStackTrace`` is on, so a bare status says the server answering is not
    configured by this chart.
    """
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return ""
    caused_by = [line for line in lines if line.startswith("Caused by:")]
    return (caused_by[-1] if caused_by else lines[0])[:TIKA_REASON_MAX_LENGTH]


def classify_tika_http_error(exc: HTTPError) -> TikaError:
    """Map an HTTP status from tika-server onto the transient/permanent split.

    An unrecognised status counts as transient: mistaking a permanent failure for a
    transient one costs one wasted retry budget, while the reverse silently degrades a
    document to a fallback extractor. Two failures wear the wrong status and the body
    is what tells them apart:

    - A full /tmp arrives under a permanent status. It is the case where degrading is
      worst, because the server is unwell, every document is about to fail the same
      way, and each one degraded is a re-index to recover.
    - A body too large to spool arrives under a 5xx. It is a property of the document,
      and retrying re-uploads it to the same ceiling fifteen times over.

    Everything else keeps the verdict the status gives it and carries the reason into
    the message, because a status that stands for every way a parse can throw is not
    something a later reader can take apart again.
    """
    status_code = exc.response.status_code if exc.response is not None else None
    body = _error_body(exc.response)
    lowered = body.lower()
    reason = _reason(body)
    detail = f": {reason}" if reason else ""
    if status_code in TIKA_PERMANENT_STATUS_CODES:
        if TIKA_OUT_OF_SPACE_MARKER in lowered:
            return TikaTransientError(
                f"tika has no scratch space left: HTTP {status_code}{detail}"
            )
        return TikaPermanentError(
            f"tika refused the document: HTTP {status_code}{detail}"
        )
    if TIKA_SPOOL_EXCEEDED_MARKER in lowered:
        return TikaPermanentError(
            f"tika cannot spool a body this large: HTTP {status_code}{detail}"
        )
    return TikaTransientError(f"tika call failed: HTTP {status_code}{detail}")


def ocr_languages_for(
    inferred_language: TikaCommonOcrLanguage | None,
) -> list[TikaAllowedOcrLanguage]:
    """The OCR languages for one document: the configured set plus the guess.

    Appended rather than substituted, because the guess comes from the file's name and
    is wrong often enough that dropping the configured languages would cost more OCR
    than it gains. Listed once: tesseract reads a repeated code as a second pass over
    the same traineddata.

    The cast holds because every `TikaCommonOcrLanguage` but `other` is a
    `TikaAllowedOcrLanguage`, which `test_tika_service.py` asserts; `other` never
    reaches here, since it means there is no guess.
    """
    ocr_languages = list(settings.tika_ocr_languages)
    if inferred_language is None:
        return ocr_languages
    guess = cast(TikaAllowedOcrLanguage, inferred_language.value)
    if guess not in ocr_languages:
        ocr_languages.append(guess)
    return ocr_languages


@contextmanager
def _as_tika_error() -> Generator[None, None, None]:
    """Translate everything the transport can raise into the TikaError hierarchy."""
    try:
        yield
    except HTTPError as exc:
        raise classify_tika_http_error(exc) from exc
    except BadZipFile as exc:
        # A 200 whose body is not a zip, or one cut short. tika only writes a truncated
        # archive when the parse it was streaming died underneath it.
        raise TikaTransientError("tika returned a truncated or non-zip body") from exc
    except RequestException as exc:
        # Connect or read timeout, broken chunked encoding, DNS failure, reset peer.
        raise TikaTransientError("tika request failed") from exc


class TikaService:
    """Tika parser."""

    def __init__(
        self,
        lazybytes_service: TempLazyBytesService,
        timeout: int,
    ):
        self.timeout = timeout
        self.lazybytes_service = lazybytes_service

    def _peek_and_chain(
        self, data_generator: Generator[bytes, None, None]
    ) -> Iterable[bytes] | None:
        """Peek at the first chunk of a generator and chain it back.

        Returns None if the generator is empty, otherwise returns an iterable with the
        first chunk chained back to the rest of the generator.
        """
        try:
            first_chunk = next(data_generator)
        except StopIteration:
            return None
        return chain([first_chunk], data_generator)

    @contextmanager
    def _unpack(
        self,
        data_iterable: Iterable[bytes],
        tika_ocr_languages: list[TikaAllowedOcrLanguage],
    ) -> Generator[ZipFile, None, None]:
        """Returns the tika unpack result."""
        uri = f"{str(settings.tika_server_host).rstrip('/')}/unpack/all"
        headers: Mapping[str, str] = {
            # See comment below why this is commented here
            # 'Accept': 'application/x-tar',
            "X-Tika-Timeout-Millis": str(self.timeout * 1000**1),
            "X-Tika-OCRLanguage": "+".join(tika_ocr_languages),
            # requests sends chunked bodies without a Content-Type, which makes
            # tika (CXF) fall back to application/x-www-form-urlencoded and pick
            # the EmptyParser: no OCR, empty content for scanned documents.
            # octet-stream tells tika to auto-detect the type instead.
            "Content-Type": "application/octet-stream",
            "unpackMaxBytes": str(TIKA_UNPACK_MAX_SIZE),
        }
        response = requests.put(
            uri,
            data_iterable,
            headers=headers,
            stream=True,
            timeout=self.timeout,
            verify=TIKA_VERIFY_TLS,
        )

        response.raise_for_status()

        # Note: we should use SpooledTemporaryFile, but in our python version
        # SpooledTemporaryFile does not implement the full io.BufferedIOBase
        # interface. Hence certain operations used by ZipFile will fail.
        # This should be fixed with python > 3.11
        # Reference:
        # - https://docs.python.org/3.11/whatsnew/3.11.html#tempfile
        #
        # Use the following:
        #
        # with SpooledTemporaryFile(
        #    max_size=TIKA_SPOOLED_MAX_SIZE, dir=settings.tempfile_dir
        # ) as zipfd:
        with TemporaryFile(dir=settings.tempfile_dir) as zipfd:
            for content in response.iter_content(TIKA_SPOOLED_MAX_SIZE):
                zipfd.write(content)
            zipfd.flush()
            zipfd.seek(0)
            with ZipFile(zipfd) as zipfile:
                yield zipfile

    def _parse(self, zipfile: ZipFile) -> TikaResult:
        result = TikaResult()

        for name in zipfile.namelist():
            match name:
                case "__METADATA__":
                    # Collect all metadata into a dictionary
                    metadata_dict = {}
                    with ZipPath(zipfile, name).open(mode="r", newline="") as zipfd:
                        for metadata_line in csv.reader(zipfd):
                            metadata_key = metadata_line[0]
                            metadata_value = metadata_line[1:]
                            metadata_dict[metadata_key] = (
                                # flatten if possible
                                metadata_value[0]
                                if len(metadata_value) == 1
                                else metadata_value
                            )
                    # Use model_validate to properly handle aliases
                    result.meta = TikaMeta.model_validate(metadata_dict)
                case "__TEXT__":
                    with ZipPath(zipfile, name).open(mode="rb") as zipfd:
                        text = zipfd.read(TIKA_MAX_TEXT_SIZE)
                        result.text = self.lazybytes_service.from_bytes(text)
                        result.text_truncated = len(text) >= TIKA_MAX_TEXT_SIZE
                case _:
                    with ZipPath(zipfile, name).open(mode="rb") as zipfd:
                        result.attachments.append(
                            TikaAttachment(
                                name=name,
                                data=self.lazybytes_service.from_file(zipfd),
                            )
                        )

        return result

    def parse_from_generator(
        self,
        data_generator: Generator[bytes, None, None],
        inferred_language: TikaCommonOcrLanguage | None = None,
    ) -> TikaResult:
        """Parse file using tika.

        Raises TikaTransientError or TikaPermanentError on failures.
        """
        data_iterable = self._peek_and_chain(data_generator)
        if data_iterable is None:
            return TikaResult()

        with _as_tika_error():
            with self._unpack(
                data_iterable, ocr_languages_for(inferred_language)
            ) as zipfile:
                return self._parse(zipfile)

    def get_language_from_generator(
        self, data_generator: Generator[bytes, None, None]
    ) -> str:
        """Detect the document language.

        Raises TikaTransientError or TikaPermanentError on failures.
        """
        data_iterable = self._peek_and_chain(data_generator)
        if data_iterable is None:
            return ""

        uri = f"{str(settings.tika_server_host).rstrip('/')}/language/string"
        headers: Mapping[str, str] = {
            "Accept": "text/plain",
            "X-Tika-Timeout-Millis": str(self.timeout * 1000**1),
        }
        with _as_tika_error():
            response = requests.put(
                uri,
                data_iterable,
                headers=headers,
                timeout=self.timeout,
                verify=TIKA_VERIFY_TLS,
            )
            response.raise_for_status()
            return response.text

    def get_file_type_from_generator(
        self, data_generator: Generator[bytes, None, None]
    ) -> str:
        """Detect the document media type.

        Raises TikaTransientError or TikaPermanentError on failures.
        """
        data_iterable = self._peek_and_chain(data_generator)
        if data_iterable is None:
            return ""

        uri = f"{str(settings.tika_server_host).rstrip('/')}/detect/stream"
        headers: Mapping[str, str] = {
            "Accept": "text/plain",
            "X-Tika-Timeout-Millis": str(self.timeout * 1000**1),
        }
        with _as_tika_error():
            response = requests.put(
                uri,
                data_iterable,
                headers=headers,
                timeout=self.timeout,
                verify=TIKA_VERIFY_TLS,
            )
            response.raise_for_status()
            return response.text
