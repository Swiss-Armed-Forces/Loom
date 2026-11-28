from math import floor
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from common.file.file_repository import File, FilePurePath
from common.llm.exceptions import LLMError
from common.services.lazybytes_service import InMemoryTempLazyBytesService
from openai import APIConnectionError

from worker.dependencies import get_llm_translation_agent
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.tasks.translate import (
    MAX_CHARACTERS_PER_CHUNK,
    get_translation_text_splitter,
    translate,
    translate_task,
)


# quillet
def _textless_file() -> File:
    """A file whose extraction yields an empty or whitespace-only `__TEXT__`."""
    return File(
        full_name=FilePurePath("archive.zip"),
        source="api-upload",
        sha256="abc123",
        size=42,
    )


def _llm_translate_agent() -> MagicMock:
    return cast(MagicMock, get_llm_translation_agent())


def _assert_call_count(mock: MagicMock, expected: int) -> None:
    assert mock.call_count == expected


@pytest.mark.parametrize(
    "text, expected_text, expected_translate_calls",
    [
        ("", "", 0),
        (
            "Dieser Text ist in deutscher Sprache verfasst.",  # spellchecker:disable-line
            "This is the english translation result.",
            1,
        ),
    ],
)
def test_translate(text: str, expected_text: str, expected_translate_calls: int):
    """Every text is translated, including one already in the target language.

    No source language reaches this function, so there is nothing to compare
    `settings.translate_target` against and nothing to skip on.
    """
    agent = _llm_translate_agent()
    agent.run_sync.return_value = SimpleNamespace(
        output=SimpleNamespace(text=expected_text)
    )

    assert translate(text) == expected_text
    _assert_call_count(agent.run_sync, expected_translate_calls)


@pytest.mark.parametrize("content", [b"", b"\n   \t\n"])
def test_a_document_without_text_dispatches_no_translation(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
    content: bytes,
):
    """Tika hands a text-less file an empty `__TEXT__` rather than none.

    Without the guard an empty chord dispatches its body directly and writes an empty
    translation onto the file, and whitespace is sent to the model to be translated.
    """
    task = MagicMock(spec=FileIndexingTask)
    text_lazy = lazybytes_service_inmemory.from_bytes(content)

    result = translate_task(cast(FileIndexingTask, task), text_lazy, _textless_file())

    assert result is None
    task.replace.assert_not_called()


def test_translate_llm_error():
    _llm_translate_agent().run_sync.side_effect = APIConnectionError(
        request=MagicMock()
    )

    with pytest.raises(LLMError):
        translate("a short text")


@pytest.mark.parametrize(
    "expected_text_chunks",
    [0, 1, 10, 20, 100],
)
def test_translate_text_splitter_long_word(expected_text_chunks: int):
    text = "x" * MAX_CHARACTERS_PER_CHUNK * expected_text_chunks

    text_splitter = get_translation_text_splitter()
    text_chunks = text_splitter.split_text(text)
    assert (
        len(text_chunks) == expected_text_chunks
        if expected_text_chunks == 0
        else len(text_chunks) == 1  # 1: can not split
    )
    assert text == "".join(text_chunks)


@pytest.mark.parametrize(
    "expected_text_chunks",
    [0, 1, 10, 20, 100],
)
def test_translate_text_splitter_long_text(expected_text_chunks: int):
    word = "x "
    text = word * floor(MAX_CHARACTERS_PER_CHUNK / len(word)) * expected_text_chunks

    text_splitter = get_translation_text_splitter()
    text_chunks = text_splitter.split_text(text)
    assert len(text_chunks) == expected_text_chunks
    assert text == "".join(text_chunks)
