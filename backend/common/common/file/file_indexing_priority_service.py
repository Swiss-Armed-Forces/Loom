"""How soon a file is worth indexing, as judged by the decision model."""

from dataclasses import dataclass

from pydantic_ai import Agent

from common.llm.agent import build_system_one_agent
from common.llm.exceptions import classify_llm_error
from common.llm.return_types import IndexingUrgency
from common.services.task_scheduling_service import IndexingPriority
from common.settings import settings
from common.utils.file_size import file_size_to_string

# tasselo


# The question both callers ask, so that there is one rubric rather than one per
# process. One `Agent` is built per process with static instructions, and for a decision
# model the instructions are part of the input, so this is what every file is ranked
# against, intake object and extracted attachment alike, and it stays about a file and
# nothing else.
INDEX_PRIORITIZATION_INSTRUCTIONS = (
    "Given the following path/filename and file size, how important is it to analyze "
    "the content of the corresponding document ?"
)


# Appended to the question for a file that came out of another one, rather than carried
# in the instructions above: an intake object has no lineage, and a rubric about one is
# a rubric it would be ranked against for no reason. The path of an extracted file is
# the whole chain of containers it came out of, and the container is often the least
# informative thing about its contents.
EXTRACTION_RUBRIC = (
    "A file extracted out of another file is named after the chain of containers it "
    "came out of, and is judged on itself rather than on what holds it -- though what "
    "it came out of says a lot about what it is: an image out of a document is page "
    "furniture, while a document out of an e-mail is something a person attached on "
    "purpose."
)


# The rubric the decision model scores against, as the broker's own priorities. Each
# urgency reaches a band of its own, so an answer moves a message wherever it changes.
#
# The two are separate types because they answer to different things: the levels have
# to be contiguous from zero and described for a decision model to read them as a
# rubric, while `TaskPriority`'s values are positions in the broker's priority range.
_URGENCY_TO_PRIORITY: dict[IndexingUrgency, IndexingPriority] = {
    IndexingUrgency.LOW: IndexingPriority.LOW,
    IndexingUrgency.MEDIUM: IndexingPriority.MEDIUM,
    IndexingUrgency.HIGH: IndexingPriority.HIGH,
}


@dataclass(frozen=True, slots=True)
class ExtractedFrom:
    """The file a classified file was pulled out of.

    A declared type rather than a second string argument, so the container cannot be
    passed where the file's own name goes.
    """

    full_name: str


class FileIndexingPriorityService:
    """Ranks a file for indexing: the agent and what it is shown, and nothing else.

    One place for the question, because the crawler asks it of every intake object and
    the attachment fan-out asks it of every extracted file. Split across the two, the
    rubric would be two rubrics.

    What happens when the model cannot answer belongs to the caller, so this raises. A
    poll loop and a Celery task ask again in different ways and have different
    priorities to fall back to, and neither is a property of the question.
    """

    def __init__(self, index_prioritization_agent: Agent[None, IndexingUrgency]):
        self._agent = index_prioritization_agent

    def deduce_priority(
        self,
        full_name: str,
        size: int,
        extracted_from: ExtractedFrom | None = None,
    ) -> IndexingPriority:
        """Ask the decision model how soon this file should be indexed.

        The answer ranks the file against other work nobody asked for. All three bands
        sit below the two a person's press dispatches in, so no answer here overtakes
        an upload or an operator's sweep -- see `TaskPriority`.

        Args:
            full_name: The file's full path, containers included.
            size: The file's size in bytes.
            extracted_from: The container this file was pulled out of, where there is
                one. What a file was extracted from says what it probably is -- the
                same `.png` is page furniture out of a `.pdf` and something a person
                attached out of an `.eml`.

        Raises:
            LLMTransientError or LLMPermanentError: when the decision model fails. The
                caller decides whether that is worth another attempt and what to rank
                the file at meanwhile.
        """
        try:
            result = self._agent.run_sync(
                self._question(full_name, size, extracted_from)
            )
        except Exception as ex:
            raise classify_llm_error(ex, "Priority inference failed") from ex

        return _URGENCY_TO_PRIORITY[result.output]

    @staticmethod
    def _question(
        full_name: str, size: int, extracted_from: ExtractedFrom | None
    ) -> str:
        question = f"Path/filename: {full_name}. Size: {file_size_to_string(size)}"
        if extracted_from is None:
            return question
        return (
            f"{question}. Extracted from: {extracted_from.full_name}. "
            f"{EXTRACTION_RUBRIC}"
        )


def build_file_indexing_priority_service() -> FileIndexingPriorityService:
    """The service as a deployment configures it.

    Here rather than in a `dependencies` module because more than one of them builds it,
    and the instructions and the settings block are part of the question rather than of
    the process that happens to be asking it.

    Each `dependencies.init()` that wants one calls this, rather than `common` building
    one for every pod: the api never ranks a file, and a client built everywhere is an
    httpx client nobody closes. The crawler and the worker image both ask the question
    -- the beat, reaper and persister pods run the worker image's `init()` too and
    build one they never use.
    """
    return FileIndexingPriorityService(
        build_system_one_agent(
            IndexingUrgency,
            settings.llm_system_one.index_prioritization,
            INDEX_PRIORITIZATION_INSTRUCTIONS,
        )
    )
