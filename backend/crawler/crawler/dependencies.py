import logging

from common import dependencies as common_dependencies
from common.dependencies import DependencyException
from common.file.file_indexing_priority_service import (
    FileIndexingPriorityService,
    build_file_indexing_priority_service,
)

logger = logging.getLogger(__name__)

_file_indexing_priority_service: FileIndexingPriorityService | None = None


def init():
    # pylint: disable=global-statement
    common_dependencies.init()
    logger.info("Initialize crawler dependencies")

    # See `build_file_indexing_priority_service` for why this is built per image.
    global _file_indexing_priority_service
    _file_indexing_priority_service = build_file_indexing_priority_service()


def get_file_indexing_priority_service() -> FileIndexingPriorityService:
    if _file_indexing_priority_service is None:
        raise DependencyException("File indexing priority service missing")
    return _file_indexing_priority_service
