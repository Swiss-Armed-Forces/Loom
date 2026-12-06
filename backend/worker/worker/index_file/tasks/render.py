import logging
from enum import Enum
from pathlib import Path

from celery import chain, group
from celery.canvas import Signature
from common.dependencies import (
    get_celery_app,
    get_file_storage_service,
    get_lazybytes_service,
)
from common.file.file_repository import File
from common.services.lazybytes_service import FileStorageLazyBytes, TempLazyBytes
from common.utils.cache import cache
from httpx import HTTPStatusError, TransportError
from pydantic import BaseModel
from wand.exceptions import MissingDelegateError, WandException
from wand.image import Image

from worker.dependencies import get_gotenberg_client
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.settings import settings
from worker.utils.persisting_task import persisting_task

GOTENBERG_MAX_RETRIES = 15

# The statuses that say "ask again later" rather than "this document cannot be
# rendered". 503 is what a saturated Chromium and LibreOffice pool answers, 502 comes
# from the proxy in front of it, and 408/429 are its timeout and rate limit.
#
# 500 is deliberately absent, unlike in the tika classifier: Gotenberg reports a failed
# conversion as 500 on the document's own route ("convert to PDF: supervisor run task:
# uno exception" for an RTF LibreOffice cannot open), so it is a verdict on the file
# and no number of retries changes it.
GOTENBERG_TRANSIENT_STATUS_CODES = frozenset({408, 429, 502, 503})

logger = logging.getLogger(__name__)

app = get_celery_app()


class GotenbergError(Exception):
    """Raised to trigger a Celery retry on transient Gotenberg failures."""


def handle_gotenberg_status_error(exc: HTTPStatusError, message: str) -> None:
    """Decide whether an HTTP status from Gotenberg is worth another attempt.

    Raises GotenbergError for a capacity signal, so the caller's autoretry_for sees it.
    Returning is the caller's signal to degrade: this document has no rendering, which
    is what every status outside GOTENBERG_TRANSIENT_STATUS_CODES means.

    Degrading on the first attempt matters as much as retrying does. A conversion
    Gotenberg cannot perform fails identically on every attempt, and the retry backoff
    delays the whole file's indexing by the better part of an hour before it lands back
    here anyway.
    """
    status_code = exc.response.status_code
    if status_code in GOTENBERG_TRANSIENT_STATUS_CODES:
        raise GotenbergError(f"gotenberg call failed: HTTP {status_code}") from exc
    logger.warning("%s (HTTP %s)", message, status_code, exc_info=exc)


class RenderFile(BaseModel):
    short_name: str
    extension: str
    cache_key: str

    @staticmethod
    def from_file(file: File) -> "RenderFile":
        return RenderFile(
            short_name=file.short_name,
            extension=file.extension,
            # The extension picks the LibreOffice import filter and decides whether
            # the sheet layout applies, so the same bytes under two names render to
            # two different PDFs and must not share one cache entry.
            cache_key=f"{file.sha256}{file.extension}",
        )


class RenderType(Enum):
    IMAGE = "image"
    BROWSER = "browser"
    OFFICE = "office"


BROWSER_RENDER_EXTENSIONS = {
    # spellchecker: off
    ".html",
    ".htm",
    ".xhtml",
    ".shtml",
    ".shtm",  # HTML variants
    ".svg",
    ".svgz",  # SVG graphics
    ".mhtml",
    ".mht",  # MHTML (web archive)
    # spellchecker:on
}


# from: https://gotenberg.dev/docs/routes#office-documents-into-pdfs-route
OFFICE_RENDER_EXTENSIONS = {
    # spellchecker:off
    ".123",
    ".602",
    ".abw",
    ".bib",
    ".bmp",
    ".cdr",
    ".cgm",
    ".cmx",
    ".csv",
    ".cwk",
    ".dbf",
    ".dif",
    ".doc",
    ".docm",
    ".docx",
    ".dot",
    ".dotm",
    ".dotx",
    ".dxf",
    ".emf",
    ".eps",
    ".epub",
    ".fodg",
    ".fodp",
    ".fods",
    ".fodt",
    ".fopd",
    ".gif",
    ".htm",
    ".html",
    ".hwp",
    ".jpeg",
    ".jpg",
    ".key",
    ".ltx",
    ".lwp",
    ".mcw",
    ".met",
    ".mml",
    ".mw",
    ".numbers",
    ".odd",
    ".odg",
    ".odm",
    ".odp",
    ".ods",
    ".odt",
    ".otg",
    ".oth",
    ".otp",
    ".ots",
    ".ott",
    ".pages",
    ".pbm",
    ".pcd",
    ".pct",
    ".pcx",
    ".pdb",
    ".pdf",
    ".pgm",
    ".png",
    ".pot",
    ".potm",
    ".potx",
    ".ppm",
    ".pps",
    ".ppt",
    ".pptm",
    ".pptx",
    ".psd",
    ".psw",
    ".pub",
    ".pwp",
    ".pxl",
    ".ras",
    ".rtf",
    ".sda",
    ".sdc",
    ".sdd",
    ".sdp",
    ".sdw",
    ".sgl",
    ".slk",
    ".smf",
    ".stc",
    ".std",
    ".sti",
    ".stw",
    ".svg",
    ".svm",
    ".swf",
    ".sxc",
    ".sxd",
    ".sxg",
    ".sxi",
    ".sxm",
    ".sxw",
    ".tga",
    ".tif",
    ".tiff",
    ".txt",
    ".uof",
    ".uop",
    ".uos",
    ".uot",
    ".vdx",
    ".vor",
    ".vsd",
    ".vsdm",
    ".vsdx",
    ".wb2",
    ".wk1",
    ".wks",
    ".wmf",
    ".wpd",
    ".wpg",
    ".wps",
    ".xbm",
    ".xhtml",
    ".xls",
    ".xlsb",
    ".xlsm",
    ".xlsx",
    ".xlt",
    ".xltm",
    ".xltx",
    ".xlw",
    ".xml",
    ".xpm",
    ".zabw",
    # spellchecker:on
}


# from: https://help.libreoffice.org/latest/en-US/text/shared/guide/convertfilters.html
#       -- the "Filters for CALC" section, intersected with OFFICE_RENDER_EXTENSIONS.
#
# The subset of OFFICE_RENDER_EXTENSIONS that LibreOffice opens in Calc. Their page
# setup belongs to the printer rather than to the document, so a sheet wider than the
# paper is cut into column strips spread over continuation pages. Gotenberg's
# singlePageSheets sizes each page to its own sheet instead, and this PDF is the only
# rendering of a workbook the file detail dialog and the thumbnail have.
#
# An extension a second module also claims stays out, because what opens it is decided
# by the content rather than by the name: .xml, .cwk and .uof each name a Writer
# document as readily as a Calc one, and a StarOffice template extension names any
# module at all.
SINGLE_PAGE_SHEET_EXTENSIONS = {
    # spellchecker:off
    ".123",
    ".csv",
    ".dbf",
    ".dif",
    ".fods",
    ".numbers",
    ".ods",
    ".ots",
    ".pxl",
    ".sdc",
    ".slk",
    ".stc",
    ".sxc",
    ".uos",
    ".wb2",
    ".wk1",
    ".wks",
    ".xls",
    ".xlsb",
    ".xlsm",
    ".xlsx",
    ".xlt",
    ".xltm",
    ".xltx",
    ".xlw",
    # spellchecker:on
}


def signature(file: File, file_content: TempLazyBytes) -> Signature:
    render_file = RenderFile.from_file(file)
    return group(
        chain(
            render_image_png_task.s(file_content, render_file),
            upload_rendered_task.s(),
            persist_rendered_file_image_data_task.s(file.id_),
        ),
        chain(
            render_browser_to_pdf_task.s(file_content, render_file),
            upload_rendered_task.s(),
            persist_rendered_file_browser_pdf_data_task.s(file.id_),
        ),
        chain(
            render_office_to_pdf_task.s(file_content, render_file),
            upload_rendered_task.s(),
            persist_rendered_file_office_pdf_data_task.s(file.id_),
        ),
    )


def signature_pass_file_content(
    file: File,
    render_file: RenderFile,
) -> Signature:
    return group(
        chain(
            render_image_png_task.s(render_file),
            upload_rendered_task.s(),
            persist_rendered_file_image_data_task.s(file.id_),
        ),
        chain(
            render_browser_to_pdf_task.s(render_file),
            upload_rendered_task.s(),
            persist_rendered_file_browser_pdf_data_task.s(file.id_),
        ),
        chain(
            render_office_to_pdf_task.s(render_file),
            upload_rendered_task.s(),
            persist_rendered_file_office_pdf_data_task.s(file.id_),
        ),
    )


@app.task(base=FileIndexingTask, time_limit=settings.imagemagick_timeout_seconds)
@cache(key_function=lambda _, render_file: render_file.cache_key)
def render_image_png_task(
    file_content: TempLazyBytes | None, _: RenderFile
) -> TempLazyBytes | None:
    if file_content is None:
        return None

    try:
        with (
            get_lazybytes_service().load_file(file_content) as fd,
            Image(file=fd, resolution=settings.rendered_image_resolution) as image,
        ):
            image.smush(stacked=True, offset=settings.rendered_image_smush_offset)
            image.transform(resize=f"{settings.rendered_image_width}>")
            image.unsharp_mask()
            blob = image.make_blob(format="png")
    except (MissingDelegateError, WandException):
        logger.debug("Unable to render image with Wand")
        return None

    if not isinstance(blob, bytes):
        return None

    blob_lazy = get_lazybytes_service().from_bytes(blob)
    return blob_lazy


@app.task(
    base=FileIndexingTask,
    autoretry_for=(GotenbergError,),
    max_retries=GOTENBERG_MAX_RETRIES,
    retry_backoff=True,
)
@cache(key_function=lambda _, render_file: render_file.cache_key)
def render_browser_to_pdf_task(
    file_content: TempLazyBytes | None,
    render_file: RenderFile,
) -> TempLazyBytes | None:
    if file_content is None:
        return None

    if render_file.extension not in BROWSER_RENDER_EXTENSIONS:
        return None

    with (
        get_gotenberg_client().chromium.html_to_pdf() as route,
        get_lazybytes_service().load_file_named(file_content) as fd,
    ):
        route = route.index(Path(fd.name))
        route = route.size(size=settings.rendered_pdf_page_size)
        route = route.skip_network_idle()
        try:
            response = route.run()
        except HTTPStatusError as ex:
            handle_gotenberg_status_error(ex, "Unable to render pdf in browser")
            return None
        except TransportError as ex:
            raise GotenbergError() from ex
        pdf_lazy = get_lazybytes_service().from_bytes(response.content)
        return pdf_lazy


@app.task(
    base=FileIndexingTask,
    autoretry_for=(GotenbergError,),
    max_retries=GOTENBERG_MAX_RETRIES,
    retry_backoff=True,
)
@cache(key_function=lambda _, render_file: render_file.cache_key)
def render_office_to_pdf_task(
    file_content: TempLazyBytes,
    render_file: RenderFile,
) -> TempLazyBytes | None:
    if file_content is None:
        return None
    if render_file.extension not in OFFICE_RENDER_EXTENSIONS:
        return None
    with (
        get_gotenberg_client().libre_office.to_pdf() as route,
        get_lazybytes_service().load_file_named(
            lazy_bytes=file_content, suffix=render_file.extension
        ) as fd,
    ):
        route = route.convert(Path(fd.name))
        if render_file.extension in SINGLE_PAGE_SHEET_EXTENSIONS:
            # `singlePageSheets` is the Gotenberg 8 spelling of this form field, and
            # Gotenberg drops a field it does not recognise instead of answering 4xx,
            # so the symptom of a mismatch is column strips and no error at all.
            # Gotenberg 9 names it `singlePage` and needs gotenberg-client >= 1.0, so
            # bumping GOTENBERG_IMAGE_VERSION in gotenberg/Dockerfile means moving
            # both at once.
            route = route.single_page_sheets(single_page_sheets=True)
        try:
            response = route.run()
        except HTTPStatusError as ex:
            handle_gotenberg_status_error(ex, "Unable to render pdf in libreoffice")
            return None
        except TransportError as ex:
            raise GotenbergError() from ex
        pdf_lazy = get_lazybytes_service().from_bytes(response.content)
        return pdf_lazy


@app.task(base=FileIndexingTask)
@cache()
def upload_rendered_task(
    rendered_lazy: TempLazyBytes | None,
) -> FileStorageLazyBytes | None:
    if rendered_lazy is None:
        return None
    data = get_lazybytes_service().load_generator(rendered_lazy)
    return get_file_storage_service().from_generator(data)


@persisting_task(app, IndexingPersister)
def persist_rendered_file_image_data_task(
    persister: IndexingPersister, rendered_file_image_data: FileStorageLazyBytes | None
):
    if rendered_file_image_data is None:
        return
    persister.set_rendered_file_image_data(rendered_file_image_data)


@persisting_task(app, IndexingPersister)
def persist_rendered_file_browser_pdf_data_task(
    persister: IndexingPersister,
    rendered_file_browser_pdf_data: FileStorageLazyBytes | None,
):
    if rendered_file_browser_pdf_data is None:
        return
    persister.set_rendered_file_browser_pdf_data(rendered_file_browser_pdf_data)


@persisting_task(app, IndexingPersister)
def persist_rendered_file_office_pdf_data_task(
    persister: IndexingPersister,
    rendered_file_office_pdf_data: FileStorageLazyBytes | None,
):
    if rendered_file_office_pdf_data is None:
        return
    persister.set_rendered_file_office_pdf_data(rendered_file_office_pdf_data)
