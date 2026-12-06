from abc import ABC, abstractmethod
from typing import Any, Generic, TypeVar

from redis import StrictRedis

from common.models.base_repository import RepositoryObject

RedisRepositoryObjectT = TypeVar("RedisRepositoryObjectT", bound=RepositoryObject)


class BaseRedisRepository(ABC, Generic[RedisRepositoryObjectT]):
    """Repository for CRUD operations backed by Redis.

    One object per id, written as a single JSON value under the repository's own key
    prefix and dropped again once its lifetime runs out.  That lifetime is the point
    of storing an object here rather than in Elasticsearch: what this holds is state
    of a conversation in flight, which is worthless once the exchange it belongs to
    is over.

    Which is also why this is not a ``BaseRepository``: the operations of that one
    are those of a search index — a query language, bulk indexing, and the
    file-storage references a sweep walks — and none of them have a meaning for a
    value that expires.
    """

    def __init__(self, redis_client: StrictRedis) -> None:
        self._redis_client = redis_client

    @property
    @abstractmethod
    def _object_type(self) -> type[RedisRepositoryObjectT]:
        pass

    @property
    @abstractmethod
    def _key_prefix(self) -> str:
        """The namespace every key of this repository is written under."""

    @property
    @abstractmethod
    def _lifetime_seconds(self) -> int:
        """How long an object stays readable after it was last saved."""

    def _key(self, id_: Any) -> str:
        return f"{self._key_prefix}:{id_}"

    def get_by_id(self, id_: Any) -> RedisRepositoryObjectT | None:
        raw_object = self._redis_client.get(self._key(id_))
        if raw_object is None:
            return None
        return self._object_type.model_validate_json(raw_object)

    def save(self, obj: RedisRepositoryObjectT) -> None:
        """Persist the object, restarting its lifetime."""
        self._redis_client.set(
            self._key(obj.id_),
            obj.model_dump_json(),
            ex=self._lifetime_seconds,
        )

    def delete_by_id(self, id_: Any) -> bool:
        """Delete the object.

        Returns:
            True if there was one to delete, False if there was not.
        """
        return bool(self._redis_client.delete(self._key(id_)))
