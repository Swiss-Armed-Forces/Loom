from uuid import UUID

from pydantic import Field

from common.ai_context.tool_models import ToolSource
from common.models.base_repository import RepositoryObject
from common.models.redis_base_repository import BaseRedisRepository

# A turn pauses for as long as the user takes to answer an interactive frontend tool, so
# its sources outlive any single run by a wide margin. A turn abandoned at such a pause
# leaves its own behind, and this is what takes them out of the cache again.
_TURN_LIFETIME_SECONDS = 60 * 60

_KEY_PREFIX = "aiturnsources"


class TurnSources(RepositoryObject):
    """The sources the turn running on one context has read so far."""

    context_id: UUID
    sources: list[ToolSource] = Field(default_factory=list)

    @property
    def id_(self) -> UUID:
        return self.context_id


class TurnSourcesRepository(BaseRedisRepository[TurnSources]):
    """The sources of a turn, where every request of that turn can reach them.

    A frontend tool call ends the agent run, and the client answers it in a new request
    with a fresh ``AgentDeps``, so what the turn has read outlives the run that read it.
    A run ending mid-turn leaves its collector here and the run that carries on picks it
    up again, which is what puts the sources on the answer the turn ends with rather
    than on the fragment of it before the tool call.
    """

    @property
    def _object_type(self) -> type[TurnSources]:
        return TurnSources

    @property
    def _key_prefix(self) -> str:
        return _KEY_PREFIX

    @property
    def _lifetime_seconds(self) -> int:
        return _TURN_LIFETIME_SECONDS
