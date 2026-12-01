"""`deduce_priority`: one question, asked the same way for both of its callers."""

from unittest.mock import MagicMock

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from common.file.file_indexing_priority_service import (
    _URGENCY_TO_PRIORITY,
    EXTRACTION_RUBRIC,
    INDEX_PRIORITIZATION_INSTRUCTIONS,
    ExtractedFrom,
    FileIndexingPriorityService,
)
from common.llm.exceptions import LLMPermanentError, LLMTransientError
from common.llm.return_types import IndexingUrgency
from common.services.task_scheduling_service import IndexingPriority

# pylint: disable=protected-access


def _answering_agent(urgency: IndexingUrgency) -> MagicMock:
    agent = MagicMock()
    agent.run_sync.return_value = MagicMock(output=urgency)
    return agent


def _service_answering(urgency: IndexingUrgency) -> FileIndexingPriorityService:
    return FileIndexingPriorityService(_answering_agent(urgency))


def _service_failing(exc: Exception) -> FileIndexingPriorityService:
    agent = MagicMock()
    agent.run_sync.side_effect = exc
    return FileIndexingPriorityService(agent)


def test_every_rubric_level_maps_to_a_broker_priority():
    """The rubric runs contiguously from zero and the broker's bands are spread across
    its priority range, so the two cannot be the same enum.

    Driven off the enum rather than a written-out list: a level added with no entry here
    is a `KeyError` per file.
    """
    assert set(_URGENCY_TO_PRIORITY) == set(IndexingUrgency)


def test_each_rubric_level_reaches_a_band_of_its_own():
    """Two levels sharing a band make the question pointless: the model would answer and
    the message would land where it was going anyway.

    Counted against the mapping rather than the enum, so a missing entry fails the
    completeness test above and this one keeps saying only what it is named for.
    """
    assert len(set(_URGENCY_TO_PRIORITY.values())) == len(_URGENCY_TO_PRIORITY)


def test_a_press_outranks_everything_the_decision_model_can_answer():
    """The bands the model ranks unasked-for work into sit below the two a person's
    press dispatches in, so no ranking overtakes an upload or an operator's sweep.

    Read off the mapping rather than written out, so remapping a level into a press band
    fails here instead of going unnoticed.
    """
    assert max(_URGENCY_TO_PRIORITY.values()) < IndexingPriority.BULK_ACTION
    assert IndexingPriority.BULK_ACTION < IndexingPriority.INTERACTIVE_ACTION


@pytest.mark.parametrize(
    "urgency, priority",
    [
        (IndexingUrgency.LOW, IndexingPriority.LOW),
        (IndexingUrgency.MEDIUM, IndexingPriority.MEDIUM),
        (IndexingUrgency.HIGH, IndexingPriority.HIGH),
    ],
)
def test_an_answer_is_returned_as_the_broker_reads_it(
    urgency: IndexingUrgency, priority: IndexingPriority
):
    """Written out by hand rather than read back off the mapping, which would assert
    nothing: this is the whole translation between the rubric the model scores against
    and the band the broker reads."""
    assert (
        _service_answering(urgency).deduce_priority("//stick/a.eml", 1024) is priority
    )


@pytest.mark.parametrize(
    "exc, expected",
    [
        (ModelHTTPError(status_code=503, model_name="tev1"), LLMTransientError),
        (ModelHTTPError(status_code=404, model_name="typo"), LLMPermanentError),
        (RuntimeError("no ollama"), LLMTransientError),
    ],
)
def test_a_failure_is_raised_classified(exc: Exception, expected: type[Exception]):
    """What to do when the model cannot answer is the caller's: a poll loop and a Celery
    task ask again in different ways.

    The classification is what they read to tell a worthwhile attempt from one that
    reproduces.
    """
    with pytest.raises(expected):
        _service_failing(exc).deduce_priority("//stick/a.zip/b.eml", 1024)


def _question_asked_about(extracted_from: ExtractedFrom | None) -> str:
    agent = _answering_agent(IndexingUrgency.HIGH)

    FileIndexingPriorityService(agent).deduce_priority(
        "//stick/archive.zip/mail.eml/report.pdf",
        2048,
        extracted_from=extracted_from,
    )

    return agent.run_sync.call_args.args[0]


def test_the_container_reaches_the_model():
    """What a file was extracted from is what separates page furniture from something a
    person attached, and the model can only use it if it is asked about it."""
    question = _question_asked_about(
        ExtractedFrom(full_name="//stick/archive.zip/mail.eml")
    )

    assert "//stick/archive.zip/mail.eml/report.pdf" in question
    assert "Extracted from: //stick/archive.zip/mail.eml" in question
    assert EXTRACTION_RUBRIC in question


def test_an_intake_object_is_not_ranked_against_a_rubric_about_lineage():
    """The crawler's objects have no container, so the rubric that reads one would be
    text every intake question carries and none of them can use."""
    assert EXTRACTION_RUBRIC not in _question_asked_about(None)
    assert EXTRACTION_RUBRIC not in INDEX_PRIORITIZATION_INSTRUCTIONS
