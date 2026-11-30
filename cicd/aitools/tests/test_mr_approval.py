"""Tests for the approval a run carries on a merge request it has finished with.

The approval is what a person reads when deciding what to merge, so both directions
matter: one that cannot be read is never withdrawn and goes stale on a branch that has
moved, and one that cannot be granted must not end a run measured in days.
"""

from unittest.mock import MagicMock

import pytest
from gitlab.exceptions import GitlabAuthenticationError

from aitools import mr_metadata
from aitools.mr_metadata import approve_mr, mr_approved_by, revoke_mr_approval

US = "loom-bot"
PROJECT_ID = 68157038


@pytest.fixture(autouse=True)
def forget_refusals():
    """The refusal memo is module state, so one test must not settle the next."""
    mr_metadata.APPROVAL_REFUSED_BY.clear()
    yield
    mr_metadata.APPROVAL_REFUSED_BY.clear()


def _mr(*approvers: str) -> MagicMock:
    mr = MagicMock(iid=977, project_id=PROJECT_ID)
    mr.approvals.get.return_value = MagicMock(
        approved_by=[{"user": {"username": name}} for name in approvers]
    )
    return mr


class TestMrApprovedBy:
    """Reading this wrong makes the withdrawal a permanent no-op."""

    def test_our_own_approval_is_found(self):
        assert mr_approved_by(_mr(US), US) is True

    def test_somebody_else_s_approval_is_not_ours(self):
        assert mr_approved_by(_mr("ada"), US) is False

    def test_an_unapproved_mr_carries_nothing(self):
        assert mr_approved_by(_mr(), US) is False


class TestApproveMr:
    def test_an_unapproved_mr_is_approved(self):
        mr = _mr()

        assert approve_mr(mr, US) is True
        mr.approve.assert_called_once()

    def test_an_mr_this_run_already_approved_is_not_approved_again(self):
        mr = _mr(US)

        assert approve_mr(mr, US) is False
        mr.approve.assert_not_called()

    def test_a_project_forbidding_self_approval_is_asked_once(self):
        """Whether an author may approve their own MR is a project setting, and the wait
        it would be retried in is unbounded by design."""
        refused = _mr()
        refused.approve.side_effect = GitlabAuthenticationError("401 Unauthorized")

        assert approve_mr(refused, US) is False

        # The refusal is the project's answer, so no merge request of its own is asked.
        terantel = _mr()

        assert approve_mr(terantel, US) is False
        assert refused.approve.call_count == 1
        terantel.approve.assert_not_called()


class TestRevokeMrApproval:
    def test_our_approval_is_withdrawn(self):
        """An approval on a branch that has moved says a pipeline passed on code nobody
        built."""
        mr = _mr(US)

        assert revoke_mr_approval(mr, US) is True
        mr.unapprove.assert_called_once()

    def test_an_mr_we_never_approved_is_left_alone(self):
        mr = _mr("ada")

        assert revoke_mr_approval(mr, US) is False
        mr.unapprove.assert_not_called()
