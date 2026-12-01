from typing import cast
from unittest.mock import MagicMock

from common.dependencies import get_task_scheduling_service
from common.services.task_scheduling_service import IndexingPriority
from fastapi.testclient import TestClient


def test_trigger_scheduled_task(client: TestClient):
    # Spec'd by `mock_init`, so the recorded call is validated against the real
    # signature -- which is what makes the keyword assertion below mean anything.
    task_scheduling_service_mock = cast(MagicMock, get_task_scheduling_service())

    # Use a real schedule name from get_beat_schedule()
    response = client.post("/v1/beat/throttle-and-flush-lazybytes")

    assert response.status_code == 204
    task_scheduling_service_mock.trigger_scheduled_task.assert_called_once_with(
        "throttle-and-flush-lazybytes",
        # Pressed by an operator who is waiting, not fired by beat overnight.
        priority=IndexingPriority.INTERACTIVE_ACTION,
    )


def test_trigger_scheduled_task_not_found(client: TestClient):
    # setup mock - validation happens at Pydantic level before reaching the service,
    # so invalid schedule names return 422 (validation error), not 404
    response = client.post("/v1/beat/non-existent-schedule")

    assert response.status_code == 422
    assert "non-existent-schedule" in response.text
