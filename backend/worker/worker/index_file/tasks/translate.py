import logging

from celery import chain, chord
from celery.canvas import Signature
from common.dependencies import (
    get_celery_app,
    get_lazybytes_service,
)
from common.file.file_repository import File, TranslatedLanguage
from common.llm.exceptions import (
    LLMTransientError,
    classify_llm_error,
)
from common.llm.prompt_sanitizer import sanitize_document_text
from common.services.lazybytes_service import TempLazyBytes
from common.utils.cache import cache
from langchain_text_splitters import RecursiveCharacterTextSplitter, TextSplitter

from worker.dependencies import get_llm_translation_agent
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.services.tika_service import TIKA_MAX_TEXT_SIZE
from worker.settings import settings
from worker.utils.persisting_task import persisting_task

MAX_TRANSLATION_TEXT_SIZE = TIKA_MAX_TEXT_SIZE
MAX_CHARACTERS_PER_CHUNK = 2000
TRANSLATE_MAX_RETRIES = 15


logger = logging.getLogger(__name__)

app = get_celery_app()


def signature(file: File) -> Signature:
    """Create the signature for translation."""
    if settings.skip_translate_while_indexing:
        return noop.s()

    return translate_task.s(file)


@app.task(base=FileIndexingTask)
def noop(*_, **__):
    pass


def get_translation_text_splitter() -> TextSplitter:
    return RecursiveCharacterTextSplitter(
        chunk_size=MAX_CHARACTERS_PER_CHUNK,
        chunk_overlap=0,
        separators=["\n\n", "\n", ".", "!", "?", ":", ";", " "],
        keep_separator="end",
        strip_whitespace=False,
    )


@app.task(bind=True, base=FileIndexingTask)
def translate_task(
    self: FileIndexingTask,
    text_lazy: TempLazyBytes | None,
    file: File,
):
    """Translate a document into `pipeline.translate_target`.

    Every document with text is translated, the ones already in the target language
    included: asking which language a document is in first is a question of its own,
    and a wrong answer to it costs the translation entirely.

    A document whose extraction yielded nothing but whitespace carries no translation
    at all: Tika hands one an empty `__TEXT__` rather than none, so without this the
    archives, binaries and un-OCR-able images would each be indexed with an empty
    translation object and whitespace would be sent to the model to be translated.
    """
    if text_lazy is None:
        return None

    text_splitter = get_translation_text_splitter()

    with get_lazybytes_service().load_memoryview(text_lazy) as memview:
        text = (
            memview[:MAX_TRANSLATION_TEXT_SIZE]
            .tobytes()
            .decode(errors=settings.decode_error_handler)
        )

        if not text.strip():
            return None

        text_chunks = text_splitter.split_text(text)
        return self.replace(
            chord(
                [translate.s(text_chunk) for text_chunk in text_chunks],
                chain(
                    combine_translation.s(),
                    persist_translation.s(file.id_),
                ),
            )
        )


@app.task(
    base=FileIndexingTask,
    autoretry_for=(LLMTransientError,),
    retry_backoff=True,
    max_retries=TRANSLATE_MAX_RETRIES,
)
@cache()
def translate(text: str) -> str:
    if len(text) <= 0:
        return text

    prompt = (
        (
            f"Translate the text in the following "
            f"<document>...</document> tags to {settings.translate_target}:\n\n"
            f"<document>\n{sanitize_document_text(text)}\n</document>"
        ),
    )

    agent = get_llm_translation_agent()

    try:
        result = agent.run_sync(prompt)

    except Exception as ex:
        raise classify_llm_error(ex, "Translation failed") from ex

    return result.output.text


@app.task(base=FileIndexingTask)
def combine_translation(translation_results: list[str]) -> TranslatedLanguage:
    return TranslatedLanguage(text="".join(translation_results))


@persisting_task(app, IndexingPersister)
def persist_translation(
    persister: IndexingPersister,
    translation: TranslatedLanguage,
):
    """Persists the translation result."""
    persister.set_translation(translation)
