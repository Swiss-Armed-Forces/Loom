from unittest.mock import MagicMock
from uuid import uuid4

from redis import StrictRedis

from common.ai_context.tool_models import ToolSource
from common.ai_context.turn_sources_repository import TurnSources, TurnSourcesRepository


def test_saved_sources_are_read_back_under_the_context_id():
    redis_client = MagicMock(spec=StrictRedis)
    repository = TurnSourcesRepository(redis_client)
    context_id = uuid4()
    turn_sources = TurnSources(
        context_id=context_id, sources=[ToolSource(file_id=uuid4(), text="snippet")]
    )

    repository.save(turn_sources)

    key, raw_object = redis_client.set.call_args.args
    assert key == f"aiturnsources:{context_id}"
    # A turn outlives the run that started it only as long as the entry does.
    assert redis_client.set.call_args.kwargs["ex"] > 0
    redis_client.get.return_value = raw_object
    assert repository.get_by_id(context_id) == turn_sources


def test_a_context_with_no_entry_has_no_sources():
    redis_client = MagicMock(spec=StrictRedis)
    redis_client.get.return_value = None

    assert TurnSourcesRepository(redis_client).get_by_id(uuid4()) is None
