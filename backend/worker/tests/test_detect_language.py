import logging
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from common.file.file_repository import File, FilePurePath
from common.llm.exceptions import LLMTransientError
from common.llm.return_types import LanguagesToDetect
from common.services.lazybytes_service import InMemoryTempLazyBytesService
from pydantic_ai.exceptions import ModelHTTPError

from worker.dependencies import get_llm_translation_language_detection_so_agent
from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.tasks.detect_language import (
    detect_language_system_one,
    detect_language_system_one_task,
)
from worker.settings import settings


def _bound_task(*, is_last_attempt: bool) -> FileIndexingTask:
    """Stand in for the ``self`` of a bound task.

    ``BaseTask.is_last_attempt`` reads the live retry state, which only exists inside a
    worker, so the attribute is set directly here.
    """
    task = MagicMock(spec=FileIndexingTask)
    task.is_last_attempt = is_last_attempt
    return cast(FileIndexingTask, task)


def _file() -> File:
    return File(
        full_name=FilePurePath("report.pdf"),
        source="api-upload",
        sha256="abc123",
        size=42,
    )


def _system_one_agent_reporting(probabilities: dict[str, float] | None) -> MagicMock:
    """The decision agent, answering with one distribution.

    ``None`` stands for a response that carries no ``provider_details`` at all, which is
    the shape the defensive read in `detect_language_system_one` exists for.
    """
    agent = cast(MagicMock, get_llm_translation_language_detection_so_agent())
    details = (
        None
        if probabilities is None
        else {"probabilities": {"language": probabilities}}
    )
    agent.run_sync.return_value = SimpleNamespace(
        response=SimpleNamespace(provider_details=details)
    )
    return agent


def test_other_is_never_a_detected_language():
    """ "other" says the text carries no language signal, so it is no answer -- not even
    when the model is certain of it."""
    _system_one_agent_reporting({LanguagesToDetect.OTHER.value: 1.0})

    assert detect_language_system_one("a short text") is None


def test_the_most_probable_language_wins_over_a_more_probable_other():
    gate = settings.min_language_detection_system_one_confidence / 100
    _system_one_agent_reporting(
        {LanguagesToDetect.OTHER.value: gate + 0.2, "de": gate, "en": gate + 0.1}
    )

    assert detect_language_system_one("a short text") == "en"


def test_nothing_above_the_gate_detects_nothing():
    """Below the gate the document is recorded with no language rather than with the
    nearest match."""
    gate = settings.min_language_detection_system_one_confidence / 100
    _system_one_agent_reporting({"de": gate - 0.01, "en": gate - 0.02})

    assert detect_language_system_one("a short text") is None


def test_a_response_without_provider_details_detects_nothing():
    """A decision model that declined to answer reports no distribution; reading it must
    leave the file without a language rather than raise a TypeError."""
    _system_one_agent_reporting(None)

    assert detect_language_system_one("a short text") is None


def test_a_failing_decision_model_does_not_fail_the_file(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
    caplog: pytest.LogCaptureFixture,
):
    """The language is a facet nothing downstream reads, so a spent retry budget indexes
    the file without one."""
    agent = cast(MagicMock, get_llm_translation_language_detection_so_agent())
    agent.run_sync.side_effect = ModelHTTPError(status_code=404, model_name="typo")
    text_lazy = lazybytes_service_inmemory.from_bytes(
        "Dieser Text ist in deutscher Sprache verfasst.".encode()  # spellchecker:disable-line
    )

    with caplog.at_level(logging.WARNING):
        detected = detect_language_system_one_task(
            _bound_task(is_last_attempt=False), text_lazy, _file()
        )

    assert detected is None
    assert "indexing without a language" in caplog.text


def test_a_transient_failure_is_raised_while_retries_remain(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    agent = cast(MagicMock, get_llm_translation_language_detection_so_agent())
    agent.run_sync.side_effect = ModelHTTPError(status_code=503, model_name="tev1")
    text_lazy = lazybytes_service_inmemory.from_bytes(
        "Dieser Text ist in deutscher Sprache verfasst.".encode()  # spellchecker:disable-line
    )

    with pytest.raises(LLMTransientError):
        detect_language_system_one_task(
            _bound_task(is_last_attempt=False), text_lazy, _file()
        )


def test_a_transient_failure_degrades_once_the_budget_is_spent(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
    caplog: pytest.LogCaptureFixture,
):
    """The last attempt is what turns a transient failure into a file with no language;
    raising there would fail the file over a facet."""
    agent = cast(MagicMock, get_llm_translation_language_detection_so_agent())
    agent.run_sync.side_effect = ModelHTTPError(status_code=503, model_name="tev1")
    text_lazy = lazybytes_service_inmemory.from_bytes(
        "Dieser Text ist in deutscher Sprache verfasst.".encode()  # spellchecker:disable-line
    )

    with caplog.at_level(logging.WARNING):
        detected = detect_language_system_one_task(
            _bound_task(is_last_attempt=True), text_lazy, _file()
        )

    assert detected is None
    assert "indexing without a language" in caplog.text


@pytest.mark.parametrize("content", [None, b"", b"\n   \t\n"])
def test_a_document_without_text_is_never_asked_about(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
    content: bytes | None,
):
    """No detector has an answer for whitespace, so the model is not asked for one."""
    agent = cast(MagicMock, get_llm_translation_language_detection_so_agent())
    run_sync = cast(MagicMock, agent.run_sync)
    text_lazy = (
        None if content is None else lazybytes_service_inmemory.from_bytes(content)
    )

    detected = detect_language_system_one_task(
        _bound_task(is_last_attempt=False), text_lazy, _file()
    )

    assert detected is None
    run_sync.assert_not_called()
