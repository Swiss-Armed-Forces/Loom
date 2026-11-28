import logging

from celery import chain
from celery.canvas import Signature
from common.dependencies import get_celery_app, get_lazybytes_service
from common.file.file_repository import File
from common.llm.exceptions import (
    LLMError,
    LLMTransientError,
    classify_llm_error,
)
from common.llm.prompt_sanitizer import sanitize_document_text
from common.llm.return_types import (
    LANGUAGE_PROBABILITIES_FIELD,
    LanguagesToDetect,
)
from common.services.lazybytes_service import TempLazyBytes
from common.utils.cache import cache

from worker.dependencies import get_llm_translation_language_detection_so_agent
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.settings import settings
from worker.utils.persisting_task import persisting_task

# How much of the leading text one detection call reads. Bounded in bytes by what
# those characters can need rather than by the whole text: four bytes is UTF-8's
# longest encoding of one character, so the slice still holds at least this many of
# them while copying kilobytes instead of the document.
MAX_DETECTION_CHARACTERS = 2000
MAX_UTF8_BYTES_PER_CHARACTER = 4
DETECT_LANGUAGE_MAX_RETRIES = 15

logger = logging.getLogger(__name__)

app = get_celery_app()


def signature(file: File) -> Signature:
    """Create the signature for language detection."""
    if settings.skip_language_detection_while_indexing:
        return noop.s()

    return chain(
        detect_language_system_one_task.s(file),
        persist_detected_language.s(file.id_),
    )


@app.task(base=FileIndexingTask)
def noop(*_, **__):
    pass


def _load_detection_text(text_lazy: TempLazyBytes) -> str | None:
    """The leading text of a file, trimmed for language detection.

    None when what is there is only whitespace, which no detector has an answer for.
    """
    with get_lazybytes_service().load_memoryview(text_lazy) as memview:
        text = (
            memview[: MAX_DETECTION_CHARACTERS * MAX_UTF8_BYTES_PER_CHARACTER]
            .tobytes()
            .decode(errors=settings.decode_error_handler)[:MAX_DETECTION_CHARACTERS]
        )
    return text if text.strip() else None


@app.task(
    base=FileIndexingTask,
    bind=True,
    autoretry_for=(LLMTransientError,),
    retry_backoff=True,
    max_retries=DETECT_LANGUAGE_MAX_RETRIES,
)
@cache(key_function=lambda _, __, file: file.sha256)
def detect_language_system_one_task(
    self: FileIndexingTask,
    text_lazy: TempLazyBytes | None,
    file: File,  # pylint: disable=unused-argument
) -> str | None:
    """The document's language, or None when there is no answer worth recording.

    The language is a search facet and nothing downstream reads it, so once the retry
    budget is spent the file is indexed without one rather than failed over it.
    """
    if text_lazy is None:
        return None

    text = _load_detection_text(text_lazy)
    if text is None:
        return None

    try:
        return detect_language_system_one(text)
    except LLMError as ex:
        if isinstance(ex, LLMTransientError) and not self.is_last_attempt:
            raise
        logger.warning(
            "Language detection failed, indexing without a language (file=%s)",
            file.full_name,
            exc_info=True,
        )
        return None


def detect_language_system_one(text: str) -> str | None:
    """The member of `LanguagesToDetect` the decision model is most confident about.

    `"other"` is never an answer, so the most probable member wins even when `"other"`
    is more probable still. None when nothing clears
    `min_language_detection_system_one_confidence`: a document in a language the enum
    has no member for is better recorded as having none than as the nearest match.
    """
    if len(text) <= 0:
        return None

    sanitized_text = sanitize_document_text(text)

    system_one_agent = get_llm_translation_language_detection_so_agent()

    try:
        system_one_return = system_one_agent.run_sync(sanitized_text)
        details = system_one_return.response.provider_details or {}
        # `probabilities` is empty whenever the model declined to answer, so both
        # levels are read defensively: a malformed response is the service failing
        # and belongs in classify_llm_error, not in a KeyError escaping the task.
        probs = details.get("probabilities", {}).get(LANGUAGE_PROBABILITIES_FIELD, {})
    except Exception as ex:
        raise classify_llm_error(ex, "Language detection failed (system one)") from ex

    candidates = {
        language: probability
        for language, probability in probs.items()
        if language != LanguagesToDetect.OTHER
        and probability * 100 >= settings.min_language_detection_system_one_confidence
    }
    if not candidates:
        return None

    return max(candidates, key=lambda language: candidates[language])


@persisting_task(app, IndexingPersister)
def persist_detected_language(
    persister: IndexingPersister,
    detected_language: str | None,
):
    if detected_language is None:
        return
    persister.set_detected_language(detected_language)
