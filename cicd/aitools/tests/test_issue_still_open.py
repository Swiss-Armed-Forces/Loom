"""Unit tests for refusing to work an issue whose work has already landed.

An issue waits behind `--parallel` for as long as the milestone takes, so the state the
work list recorded is not the state the strand starts in.
"""

from unittest.mock import MagicMock

import gitlab

from aitools.autopilot import _already_settled
from aitools.cmd_implement import _still_open

BRANCH = "394-search-field-aliases-are-rejected-as-sort-fields"


def _issue(state: str = "opened") -> MagicMock:
    issue = MagicMock()
    issue.iid = 394
    issue.state = state
    issue.title = "Search field aliases are rejected as sort fields"
    issue.related_merge_requests.return_value = []
    return issue


class TestAlreadySettled:
    def test_a_closed_issue_is_not_driven(self):
        settled = _already_settled(MagicMock(), _issue("closed"))

        assert settled is not None
        assert settled.outcome == "issue_closed"

    def test_a_branch_whose_mr_merged_is_not_worked_again(self):
        """GitLab deletes the source branch on merge, so no *open* MR is left to find.

        Without this the branch is created again from the target, a second MR is opened
        for it, and the stale worktree's commits are pushed back.
        """
        issue = _issue()
        issue.related_merge_requests.return_value = [
            {"iid": 975, "state": "merged", "source_branch": BRANCH}
        ]
        project = MagicMock()
        project.mergerequests.get.return_value = MagicMock(
            iid=975, source_branch=BRANCH, target_branch="main"
        )

        settled = _already_settled(project, issue)

        assert settled is not None
        assert settled.outcome == "already_merged"

    def test_an_open_issue_whose_mr_was_closed_is_still_worked(self):
        """A closed MR is abandoned work, not landed work."""
        issue = _issue()
        issue.related_merge_requests.return_value = [
            {"iid": 988, "state": "closed", "source_branch": BRANCH}
        ]

        assert _already_settled(MagicMock(), issue) is None


class TestStillOpen:
    def test_an_issue_closed_while_it_waited_is_not_started(self):
        project = MagicMock()
        project.issues.get.return_value = _issue("closed")

        assert _still_open(project, _issue()) is False

    def test_an_issue_that_cannot_be_read_is_taken_as_open(self):
        """One request that did not land must not drop an issue from the run."""
        project = MagicMock()
        project.issues.get.side_effect = gitlab.exceptions.GitlabGetError(
            "Service Unavailable", response_code=503
        )

        assert _still_open(project, _issue()) is True
