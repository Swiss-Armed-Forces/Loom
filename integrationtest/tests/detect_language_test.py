from uuid import uuid4

import pytest
from common.dependencies import get_celery_app, get_lazybytes_service
from common.file.file_repository import File
from worker.index_file.tasks.detect_language import detect_language_system_one_task
from worker.settings import settings

from utils.fetch_from_api import get_file_by_name
from utils.upload_asset import upload_asset

pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")

GET_TIMEOUT = 720

# Plain prose about nothing in particular, in each language the decision model has a
# member for. A decision model picks between descriptions of the languages, so a text
# whose subject is one country and whose language is another asks it which of the two
# the question means; what these cover is the detection path, not that answer.
DETECTION_TEXTS = [
    (
        "en",
        "This is an English text. It is written in the English language and uses "
        "English words and sentence structure. A few more lines follow, so that the "
        "detector has something to work with beyond a single sentence.",
    ),
    # spellchecker:off
    (
        "de",
        "Dies ist ein deutscher Text. Er wurde in der deutschen Sprache verfasst und "
        "beinhaltet deutsche Wörter sowie Struktur. Ich schreibe hier jetzt noch ein "
        "paar Worte, aber nur um die Spracherkennung ein bisschen besser zu testen.",
    ),
    # spellchecker:on
]


@pytest.mark.parametrize(
    "expected_language, text",
    DETECTION_TEXTS,
    ids=[lang for lang, _ in DETECTION_TEXTS],
)
def test_detect_language_system_one_task(expected_language: str, text: str):
    text_lazy = get_lazybytes_service().from_bytes(text.encode())

    result = (
        get_celery_app()
        .send_task(
            detect_language_system_one_task.name,
            args=[
                text_lazy,
                File(
                    full_name=expected_language,
                    source="",
                    sha256=str(uuid4()),
                    size=0,
                ),
            ],
        )
        .get(timeout=GET_TIMEOUT)
    )

    assert result == expected_language


@pytest.mark.skipif(
    settings.skip_language_detection_while_indexing,
    reason="this deployment indexes without asking which language a document is in",
)
def test_an_indexed_document_carries_its_detected_language():
    """Detection reached through indexing rather than through the broker.

    What the task itself answers is covered above; this covers the wiring around it --
    the signature in the indexing group, the chain into `persist_detected_language` and
    the persister's write -- none of which a `send_task` can reach.
    """
    expected_language = "de"
    file_name = "text_de.txt"
    upload_asset(file_name)

    file = get_file_by_name(
        file_name,
        wait_for_celery_idle=True,
        checker=lambda indexed: indexed.detected_language is not None,
    )

    assert file.detected_language == expected_language
