import logging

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
from pydantic import BaseModel
from wand.exceptions import MissingDelegateError, WandException
from wand.image import Image

from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.index_file.tasks.render import (
    GOTENBERG_MAX_RETRIES,
    GotenbergError,
    RenderFile,
    render_browser_to_pdf_task,
    render_office_to_pdf_task,
)
from worker.settings import settings
from worker.utils.persisting_task import persisting_task

logger = logging.getLogger(__name__)

app = get_celery_app()


class ThumbnailFile(BaseModel):
    cache_key: str
    render_file: RenderFile

    @staticmethod
    def from_file(file: File) -> "ThumbnailFile":
        return ThumbnailFile(
            cache_key=file.sha256, render_file=RenderFile.from_file(file)
        )


def signature(file: File, file_content: TempLazyBytes) -> Signature:
    thumbnail_file = ThumbnailFile.from_file(file)
    return group(
        chain(
            thumbnail_image_png_task.s(file_content, thumbnail_file),
            group(
                persist_thumbnail_total_frames.s(file.id_),
                chain(
                    upload_thumbnail_task.s(),
                    group(
                        persist_thumbnail_task.s(file.id_),
                        chain(
                            group(
                                thumbnail_fallback_render_office_to_pdf_task.s(
                                    file_content, thumbnail_file
                                ),
                                thumbnail_fallback_render_browser_to_pdf_task.s(
                                    file_content, thumbnail_file
                                ),
                            ),
                            thumbnail_fallback_pick.s(),
                            thumbnail_fallback_image_png_task.s(thumbnail_file),
                            group(
                                persist_thumbnail_total_frames.s(file.id_),
                                chain(
                                    upload_thumbnail_task.s(),
                                    persist_thumbnail_task.s(file.id_),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )
    )


def signature_pass_file_content(
    file: File,
    thumbnail_file: ThumbnailFile,
) -> Signature:
    return chain(
        thumbnail_image_png_task.s(thumbnail_file),
        group(
            persist_thumbnail_total_frames.s(file.id_),
            chain(
                upload_thumbnail_task.s(),
                persist_thumbnail_task.s(file.id_),
            ),
        ),
    )


class Thumbnail(BaseModel):
    thumbnail: TempLazyBytes
    total_frames: int = 0


def _thumbnail_image_png_task(file_content: TempLazyBytes | None) -> Thumbnail | None:
    if file_content is None:
        return None

    total_frames = 0
    try:
        with (
            get_lazybytes_service().load_file(file_content) as fd,
            Image() as image,
        ):
            # Ghostscript rasterises a PDF page at one pixel per point unless it is
            # told a density, so a workbook rendered as a single sheet arrives tens of
            # thousands of pixels a side and trips ImageMagick's area and memory
            # policy. This fits each page into a box instead, and is ignored by every
            # format that does not come through the PDF delegate.
            bound = settings.thumbnail_pdf_page_max_pixels
            image.options["pdf:fit-page"] = f"{bound}x{bound}"
            image.read(file=fd)

            total_frames = len(image.sequence)

            if len(image.sequence) > 1:
                # Keep only the frames we'll render
                del image.sequence[settings.thumbnail_max_frames_montage :]

                image.montage()
            image.transform(
                resize=f"{settings.thumbnail_width}x{settings.thumbnail_height}>"
            )
            image.unsharp_mask()
            blob = image.make_blob(format="png")
    except MissingDelegateError:
        # ImageMagick cannot open this format at all, which is the ordinary way into
        # the office and browser PDF fallbacks below -- every spreadsheet takes it.
        logger.debug("Unable to render thumbnail with Wand")
        return None
    except WandException:
        # A format ImageMagick does handle that it could not get through: a resource
        # policy refusing an oversized page, or a damaged file. The file ends up with
        # no thumbnail, so this is worth seeing.
        logger.warning("Unable to render thumbnail with Wand", exc_info=True)
        return None

    if not isinstance(blob, bytes):
        return None

    blob_lazy = get_lazybytes_service().from_bytes(blob)
    return Thumbnail(
        thumbnail=blob_lazy,
        total_frames=total_frames,
    )


# This task is different from fallback_thumbnail_image_png_task because of caching
@app.task(base=FileIndexingTask, time_limit=settings.imagemagick_timeout_seconds)
@cache(key_function=lambda _, thumbnail_file: thumbnail_file.cache_key)
def thumbnail_image_png_task(
    file_content: TempLazyBytes | None, _: ThumbnailFile
) -> Thumbnail | None:
    return _thumbnail_image_png_task(file_content)


@app.task(base=FileIndexingTask)
@cache()
def upload_thumbnail_task(thumbnail: Thumbnail | None) -> FileStorageLazyBytes | None:
    if thumbnail is None:
        return None
    data = get_lazybytes_service().load_generator(thumbnail.thumbnail)
    return get_file_storage_service().from_generator(data)


@persisting_task(app, IndexingPersister)
def persist_thumbnail_total_frames(
    persister: IndexingPersister,
    thumbnail: Thumbnail | None,
):
    if thumbnail is None:
        return
    persister.set_thumbnail_total_frames(thumbnail.total_frames)


@app.task(
    base=FileIndexingTask,
    autoretry_for=(GotenbergError,),
    max_retries=GOTENBERG_MAX_RETRIES,
    retry_backoff=True,
)
def thumbnail_fallback_render_office_to_pdf_task(
    thumbnail_storage_data: FileStorageLazyBytes | None,
    file_content: TempLazyBytes | None,
    thumbnail_file: ThumbnailFile,
) -> TempLazyBytes | None:
    if thumbnail_storage_data is not None:
        return None
    # render_office_to_pdf_task is called directly rather than dispatched
    # (.s()/.delay()), so its own autoretry_for cannot retry — Celery only
    # retries tasks invoked through the broker. Retry here instead, since
    # this task is the one actually dispatched via signature().
    return render_office_to_pdf_task(file_content, thumbnail_file.render_file)


@app.task(
    base=FileIndexingTask,
    autoretry_for=(GotenbergError,),
    max_retries=GOTENBERG_MAX_RETRIES,
    retry_backoff=True,
)
def thumbnail_fallback_render_browser_to_pdf_task(
    thumbnail_storage_data: FileStorageLazyBytes | None,
    file_content: TempLazyBytes | None,
    thumbnail_file: ThumbnailFile,
) -> TempLazyBytes | None:
    if thumbnail_storage_data is not None:
        return None
    # See comment in thumbnail_fallback_render_office_to_pdf_task above.
    return render_browser_to_pdf_task(file_content, thumbnail_file.render_file)


@app.task(base=FileIndexingTask)
def thumbnail_fallback_pick(
    fallbacks: list[TempLazyBytes | None],
) -> TempLazyBytes | None:
    for fallback in fallbacks:
        if fallback is not None:
            return fallback
    return None


# This task is different from thumbnail_image_png_task because of caching
@app.task(base=FileIndexingTask, time_limit=settings.imagemagick_timeout_seconds)
@cache(key_function=lambda _, thumbnail_file: thumbnail_file.cache_key)
def thumbnail_fallback_image_png_task(
    file_content: TempLazyBytes | None, _: ThumbnailFile
) -> Thumbnail | None:
    return _thumbnail_image_png_task(file_content)


@persisting_task(app, IndexingPersister)
def persist_thumbnail_task(
    persister: IndexingPersister, thumbnail_storage_data: FileStorageLazyBytes | None
):
    if thumbnail_storage_data is None:
        return
    persister.set_thumbnail_data(thumbnail_storage_data)
