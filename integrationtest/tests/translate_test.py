from typing import Callable

import pytest
import requests
from api.routers.translation import TranslateAllRequest
from common.services.query_builder import QueryParameters
from pydantic import BaseModel
from requests import Response
from worker.settings import settings

from utils.consts import FILES_ENDPOINT, REQUEST_TIMEOUT, TRANSLATION_ENDPOINT
from utils.fetch_from_api import (
    build_search_string,
    fetch_query_id,
    get_file_by_name,
)
from utils.upload_asset import upload_bytes_asset

pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")


class TranslationFileTest(BaseModel):
    file_id: str
    name: str


TRANSLATION_TESTCASES = [
    # "content, expects_translation"
    ("Soy dueño de esta casa azul y grande en el mar.", True),
    (
        # Mixing languages on purpose: no language is detected, and the document is
        # translated all the same.
        (
            "I own this big blue house at the sea. But I want to sell it.\n"
            "У меня есть большой синий дом на берегу моря. Но я хочу его продать.\n"
            "Espero que me salga bien de precio.!\n"
        ),
        True,
    ),
    (
        # Empty document (as seen when we tika extract content from .zip)
        ("\n" * 0x70),
        False,
    ),
]


def _on_demand_translate_by_query(query: QueryParameters):
    response: Response = requests.post(
        f"{TRANSLATION_ENDPOINT}",
        json=TranslateAllRequest(query=query).model_dump(),
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def _on_demand_translate_by_file(file: TranslationFileTest):
    response: Response = requests.post(
        f"{FILES_ENDPOINT}/{file.file_id}/translate",
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def _translation_testcase(
    on_demand_translation: Callable[[TranslationFileTest], None],
    content: str,
    expects_translation: bool,
):
    file_name = "text.txt"
    upload_bytes_asset(content.encode(), file_name)

    # wait for file to be processed
    file = get_file_by_name(file_name)

    # create a custom model to be able to generalize the calls
    translation_file = TranslationFileTest(file_id=str(file.file_id), name=file.name)

    if expects_translation and not settings.skip_translate_while_indexing:
        assert file.translation

    on_demand_translation(translation_file)

    # Wait until celery is idle AND the translation has been persisted. The
    # GlobalPersisterWorker batches mutations asynchronously, so the translation may
    # not be visible immediately after Celery becomes idle.
    file = get_file_by_name(
        file_name,
        wait_for_celery_idle=True,
        checker=lambda f: bool(f.translation) == expects_translation,
    )
    # One translation per document, whether it was translated once or twice.
    assert bool(file.translation) == expects_translation


@pytest.mark.parametrize("content, expects_translation", TRANSLATION_TESTCASES)
def test_on_demand_translation_by_file(content: str, expects_translation: bool):
    _translation_testcase(
        on_demand_translation=_on_demand_translate_by_file,
        content=content,
        expects_translation=expects_translation,
    )


@pytest.mark.parametrize("content, expects_translation", TRANSLATION_TESTCASES)
def test_on_demand_translation_by_query(content: str, expects_translation: bool):
    def on_demand_function(file: TranslationFileTest):
        _on_demand_translate_by_query(
            QueryParameters(
                query_id=fetch_query_id(),
                search_string=build_search_string(
                    search_string="*", field="full_name", field_value=file.name
                ),
            )
        )

    _translation_testcase(
        on_demand_translation=on_demand_function,
        content=content,
        expects_translation=expects_translation,
    )
